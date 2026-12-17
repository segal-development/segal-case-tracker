"""
Sync Service - Synchronize PJUD data with local database.

Responsibilities:
1. Take scraped data from PJUD
2. Compare with existing data in DB
3. Detect new/changed cases and movements
4. Create alerts for changes
5. Track sync history

Performance optimizations:
- Parallel case detail fetching with configurable concurrency limit
"""

import asyncio
import hashlib
import logging
import random
import re
import time
from contextlib import contextmanager
from dataclasses import dataclass, field, fields as dataclass_fields
from datetime import date, datetime, timedelta
from typing import Any, Callable, Iterable, List, Optional, Tuple, Awaitable, TypeVar
from sqlalchemy.orm import Session
from sqlalchemy import and_, case as sa_case, func, or_, select
from sqlalchemy.exc import IntegrityError, OperationalError

logger = logging.getLogger(__name__)

# A description that is just a dd/mm/yyyy date means the columns shifted.
_DATE_ONLY = re.compile(r"^\s*\d{2}/\d{2}/\d{4}\s*$")
# S8.4 (odd/tasks/feed-movimientos-sysgal.md): a movement first seen now but dated more than
# this many days before detection is history, not news, for the Sysgal feed.
HISTORIAL_DIAS = 30

# Maximum concurrent case detail fetches
MAX_CONCURRENT_FETCHES = 3

# Hard per-case ceiling for a single detail fetch+sync. The PJUD scraper drives a
# headful browser whose ops (page.evaluate / page.goto) have NO native timeout,
# so an unresponsive Shape-challenged page hangs the await indefinitely and
# freezes the whole batch — the observed "~0.3 cases/min" stall. A hang is not an
# exception, so the per-case error handling below never fires without this cutoff.
# 60s is ~10x the ~6s normal fetch: generous enough to avoid false positives,
# tight enough to cut the multi-minute stalls.
PER_CASE_DETAIL_TIMEOUT_SECONDS = 60.0

# Resetting the panel flag recovers a single bad case, but if cases time out
# back-to-back the browser/page is systemically wedged (e.g. a Shape challenge),
# not one bad case — recovery won't help. After this many consecutive timeouts,
# abort the batch like the Shape path does and let the next run start fresh.
MAX_CONSECUTIVE_TIMEOUTS = 3

# Transient navigation failures (the page did not load: DNS, connection reset,
# Playwright goto timeout, empty body). The credential is fine, so these are
# retried on the SAME case with backoff and WITHOUT re-authenticating.
# Attempts per case = 1 initial + len(backoffs) retries.
TRANSIENT_NAV_BACKOFF_SECONDS: tuple[float, ...] = (10.0, 20.0, 40.0)
TRANSIENT_NAV_MAX_ATTEMPTS = 1 + len(TRANSIENT_NAV_BACKOFF_SECONDS)
# Consecutive CASES that exhausted their transient retries → the network or
# PJUD is down for everyone; stop the batch instead of burning the cycle.
MAX_CONSECUTIVE_TRANSIENT_FAILURES = 5

# PJUD limits the detail endpoint per ACCOUNT after ~60 min of continuous detail
# scraping (worker log 2026-09-15, seen for five lawyers): the detail modal comes
# back as an empty shell (SessionExpiredError), a fresh re-auth SUCCEEDS, and the
# same case comes back empty again — while another lawyer fetches details fine
# seconds later. So an empty shell right after a successful re-auth is not a
# session problem: the credential is fine, the account is throttled. Stop the
# lawyer's batch cleanly (no second re-auth, no vault record) and let the
# staleness order + detail rotation bring the lawyer back next cycle.
PJUD_DETAIL_THROTTLE_REASON = (
    "Límite de detalle de PJUD (~60 min por cuenta): lote detenido, "
    "continúa en el próximo ciclo"
)

# Proactive rotation: stop the detail loop BEFORE the ~60 min account limit so
# the batch ends on our terms instead of PJUD's. Measured from the moment this
# batch started iterating cases (a monotonic clock), NOT from
# ``PJUDSession.created_at``: the limit is per account and per continuous
# scraping, and a session reused from the store may be hours old after only a
# short earlier batch (created_at would stop the batch before its first case),
# while a mid-batch re-auth would reset created_at without resetting the limit
# (the throttled retry above proves the new session inherits it).
DETAIL_BATCH_MAX_SECONDS = 55 * 60
DETAIL_ROTATION_REASON_MARKER = "Rotación preventiva"
DETAIL_ROTATION_REASON_TEMPLATE = (
    DETAIL_ROTATION_REASON_MARKER
    + ": {minutes} min de detalle (límite de PJUD ~60 min por cuenta), "
    "continúa en el próximo ciclo"
)
# Clock used for the cap; monkeypatch in tests. Read at call time through the
# module global so a patched attribute takes effect.
DETAIL_BATCH_CLOCK: Callable[[], float] = time.monotonic

# Raw Playwright navigation errors that mean "the page did not load".
_TRANSIENT_NAV_ERROR_RE = re.compile(
    r"net::ERR_|Timeout .*exceeded|Target (?:page, context or browser has been )?closed",
    re.IGNORECASE,
)

T = TypeVar("T")

from app.config import settings
from app.models.case import Case
from app.models.case_lawyer_source import CaseLawyerSource
from app.models.movement import Movement
from app.models.court import Court
from app.models.alert import Alert
from app.models.lawyer import Lawyer
from app.utils.rut import normalize_rut
from app.models.sync_history import SyncHistory
from app.models.webhook import Webhook
from app.models.case_priority import CasePriority
from app.models.case_deadline import CaseDeadline
from app.services.egress_guard import EGRESS_REASON_PREFIX, egress_allowed_cached
from app.core.deadlines_config import FATAL_DEADLINE_VALUES
from app.models.case_litigante import CaseLitigante
from app.models.case_notificacion import CaseNotificacion
from app.models.case_escrito import CaseEscrito
from app.models.case_exhorto import CaseExhorto
from app.models.document import Document
from app.services.cycle_timing import format_duration, timed
from app.services.listing_fingerprint import (
    canonical_listing_rows,
    compute_listing_set_fingerprint,
    format_listing_change,
    parse_listing_rows,
    per_field_values,
    serialize_listing_rows,
    truncate_raw,
)
from app.services.notification_service import NotificationService
from app.services.document_persistence import DocumentPersistenceService
from app.scrapper.pjud.exceptions import (
    CircuitOpenError,
    ConsultaSessionExpired,
    ConsultaTribunalMismatch,
    SessionExpiredError,
    SessionNotAuthenticatedError,
    ShapeChallengeError,
    TransientNavigationError,
)
from app.services.shape_cooldown import get_shape_cooldown
from app.services.deadline_engine import (
    DeadlineEngine,
    LoadedMovements,
    SemaforoTransition,
    _today_chile,
    is_medida_prejudicial,
)
from app.services.matriz_classifier import MatrizMappingCache, classify_case


def _scrub_nul_fields(obj) -> None:
    """Strip NUL (0x00) from every string field of a scraped dataclass, in place.

    PostgreSQL text columns reject NUL bytes ("A string literal cannot contain NUL
    (0x00) characters"), and PJUD PDF/HTML text occasionally carries a stray NUL
    that crashes the whole flush (poisoning the session and dropping the case).
    Scrubbing at the source guarantees no scraped string reaches the DB with one,
    across every consumer (list sync, movement detection, detail) and any field
    added later.
    """
    for f in dataclass_fields(obj):
        v = getattr(obj, f.name)
        if isinstance(v, str) and "\x00" in v:
            setattr(obj, f.name, v.replace("\x00", ""))


@dataclass
class ScrapedCase:
    """Case data from PJUD scraper."""
    rol: str
    tribunal: str
    caratulado: str
    fecha_ingreso: str
    estado_cuaderno: str
    cuaderno: str
    institucion: Optional[str] = None
    competencia: str = "civil"

    def __post_init__(self) -> None:
        _scrub_nul_fields(self)


@dataclass
class ScrapedMovement:
    """Movement data from PJUD scraper."""
    folio: str
    fecha: str
    tipo_tramite: str
    descripcion: str
    etapa: Optional[str] = None
    foja: Optional[str] = None
    tiene_documento: bool = False

    def __post_init__(self) -> None:
        _scrub_nul_fields(self)


@dataclass
class SyncResult:
    """Result of a sync operation."""
    cases_total: int = 0
    cases_new: int = 0
    cases_updated: int = 0
    #: Nuevas descartadas por el piso de anio (DETAIL_MIN_YEAR). Se cuentan
    #: para que el listado cuadre: sin esto, cases_new + cases_updated <
    #: cases_total no se puede interpretar y una perdida real pasa inadvertida.
    cases_year_skipped: int = 0
    movements_new: int = 0
    alerts_created: int = 0
    errors: List[str] = None
    
    @property
    def cases_unaccounted(self) -> int:
        """Cases the listing produced that landed in no bucket.

        Zero is the healthy value. Anything above it is a case the scraper saw
        and the database never got, without an error and without the year
        floor explaining it -- the silent leak.
        """
        return max(
            0,
            self.cases_total
            - self.cases_new
            - self.cases_updated
            - self.cases_year_skipped
            - len(self.errors or []),
        )

    def __post_init__(self):
        if self.errors is None:
            self.errors = []
    
    def to_dict(self) -> dict:
        return {
            "cases_total": self.cases_total,
            "cases_new": self.cases_new,
            "cases_updated": self.cases_updated,
            "movements_new": self.movements_new,
            "alerts_created": self.alerts_created,
            "errors": self.errors,
        }


# ============================================================================
# NotifyBudget — shared dispatch counter (ADR-005, Slice 2)
# ============================================================================


class NotifyBudget:
    """Mutable notification dispatch counter shared across all entity types in one sync.

    ADR-005: NOTIFY_MAX_PER_SYNC is a single per-sync budget that applies across
    movements + all entity types combined.  Each entity type drains from this
    shared pool rather than having its own independent cap.  Alerts are ALWAYS
    persisted; only the email/webhook DISPATCH is gated by this counter.
    """

    def __init__(self, limit: int) -> None:
        self._remaining = limit

    @classmethod
    def from_settings(cls) -> "NotifyBudget":
        """Create a budget initialised from settings.NOTIFY_MAX_PER_SYNC."""
        return cls(settings.NOTIFY_MAX_PER_SYNC)

    @property
    def remaining(self) -> int:
        return self._remaining

    def decrement(self) -> None:
        """Consume one dispatch slot (no-op if already exhausted)."""
        if self._remaining > 0:
            self._remaining -= 1

    def exhausted(self) -> bool:
        """True when no dispatch slots remain."""
        return self._remaining <= 0


# ============================================================================
# Case-detail entity persistence helpers (Slice 1b — S1-T10 + S1-T11)
# ============================================================================

# ---------------------------------------------------------------------------
# rol_year_ok: year floor for INGESTION (never create a Case older than
# DETAIL_MIN_YEAR). Mirrors the detail-rotation _year_ok used in
# _select_cases_for_detail_rotation, but applied at write time so the worker's
# SyncService.sync_cases path stops creating pre-2021 rows — the extension path
# (ingest_service) already filters; this closes the same gap for the worker.
# Fail-open: a ROL whose suffix isn't a real 4-digit year is kept, never
# silently dropped.
# ---------------------------------------------------------------------------

def _plazo_texto(next_deadline_at) -> str:
    """Frase del plazo para las alertas: distingue PRÓXIMO (futuro) de VENCIDO (pasado).

    Un ``next_deadline_at`` en el pasado NO es un "próximo plazo": es una acción
    vencida pendiente (por eso la causa sigue ROJA). Etiquetarlo como vencido evita
    la confusión de mostrar una fecha ya pasada como si viniera.
    """
    if not next_deadline_at:
        return "Sin próximo plazo activo registrado."
    fecha = next_deadline_at.date() if hasattr(next_deadline_at, "date") else next_deadline_at
    hoy = _today_chile()
    if fecha < hoy:
        dias = (hoy - fecha).days
        return f"Plazo vencido: {fecha} (hace {dias} día{'s' if dias != 1 else ''})."
    return f"Próximo plazo: {fecha}."


def _rol_year_at_least(rol: str, min_year: int) -> bool:
    """True if the ROL's trailing 4-digit year is >= min_year. Fail-open (True)
    when min_year is unset/0 or the ROL has no parseable -YYYY suffix."""
    if not min_year or min_year <= 0:
        return True
    try:
        last = rol.rsplit("-", 1)[-1]
    except (AttributeError, IndexError):
        return True
    if len(last) != 4 or not last.isdigit():
        return True
    return int(last) >= min_year


def rol_year_ok(rol: str) -> bool:
    """Year floor for INGESTION/DETAIL (``DETAIL_MIN_YEAR``)."""
    return _rol_year_at_least(rol, settings.DETAIL_MIN_YEAR)


def doc_download_year_ok(rol: str) -> bool:
    """Year floor for PDF DOWNLOAD only (``DOC_DOWNLOAD_MIN_YEAR``).

    Detail-scraping still covers all ``DETAIL_MIN_YEAR``+ cases; this only limits
    which cases' documents get downloaded/stored. Older docs stay in PJUD (we keep
    ``Document.pjud_url``) and can be fetched on demand later.
    """
    return _rol_year_at_least(rol, settings.DOC_DOWNLOAD_MIN_YEAR)


def _docs_to_download(rol: str, persisted_docs: list) -> list:
    """Persisted documents the station should try to download for ``rol``.

    Year floor (``DOC_DOWNLOAD_MIN_YEAR``): for ROLs below it only the documents
    a user explicitly asked to open (``prioridad_solicitada_at``) are kept; every
    other old document stays in PJUD exactly as before. At/above the floor all
    ``pending``/``failed`` documents are returned.
    """
    pending = [d for d in persisted_docs if d.status in ("pending", "failed")]
    if doc_download_year_ok(rol):
        return pending
    return [d for d in pending if getattr(d, "prioridad_solicitada_at", None) is not None]


def _cap_historical_documents(
    pending_docs: list,
    *,
    recent_days: int,
    cap: int,
    rol: str,
    historical_enabled: bool = True,
) -> list:
    """Pick which pending documents to download on this visit.

    Documents whose movement is dated within the last ``recent_days`` are always
    kept: they are what the lawyer needs now. The rest (older movements, and
    case-level documents with no date) are limited to ``cap``. ``cap <= 0`` means
    no cap and returns the list untouched.

    Recency is judged by date, not by "new to our DB": on a first visit every
    movement is new, so a "new" rule would cap nothing exactly where it matters.
    (A "new-and-recent" OR clause would be redundant: it is a subset of "recent".)

    Deferred documents are NOT modified: they stay ``pending``. Their JWT lives one
    hour, so a later visit to the case (which re-opens the detail) is needed to
    download them; the log line below makes that backlog measurable.

    A document attached to a movement but WITHOUT a date is treated as recent
    (fail-open). ``document_date`` comes from parsing PJUD's ``DD/MM/YYYY`` and is
    documented there as "tolerable to miss — it is metadata, not identity"; that
    stopped being true the moment it started deciding what gets deferred. PJUD has
    changed field formats underneath us before (the login field rotation), and the
    failure we must not have is urgent documents being deferred in silence. A
    case-level document (no movement) has no date BY DESIGN — texto_demanda,
    cert_envio and the multi-MB ebook — so it stays historical and capped.
    """
    # A document a user asked to open (``prioridad_solicitada_at``) is never
    # deferred or dropped: not by the cap, the recent-days window or
    # DOC_HISTORICAL_ENABLED=False. They go first, oldest request first, and
    # they count against the cap of the historical remainder.
    def _requested(d):
        v = getattr(d, "prioridad_solicitada_at", None)
        return v if isinstance(v, datetime) else None

    prioritized = sorted(
        (d for d in pending_docs if _requested(d) is not None), key=_requested
    )
    if prioritized:
        rest = [d for d in pending_docs if _requested(d) is None]
        if cap > 0:
            remaining = cap - len(prioritized)
            # Cap used up by priority docs: only the recent ones still pass.
            others = _cap_historical_documents(
                rest,
                recent_days=recent_days,
                cap=max(remaining, 1),
                rol=rol,
                historical_enabled=historical_enabled and remaining > 0,
            )
        else:
            others = _cap_historical_documents(
                rest,
                recent_days=recent_days,
                cap=cap,
                rol=rol,
                historical_enabled=historical_enabled,
            )
        return prioritized + others

    if cap <= 0 and historical_enabled:
        return pending_docs
    cutoff = datetime.utcnow() - timedelta(days=recent_days)

    def _is_recent(d) -> bool:
        if d.document_date is not None:
            return d.document_date >= cutoff
        return d.movement_id is not None

    recent = [d for d in pending_docs if _is_recent(d)]
    historical = [d for d in pending_docs if d not in recent]

    if not historical_enabled:
        # The daily station fetches only what is fresh; the history is the
        # dedicated station's job. Deferred documents stay `pending`, so
        # nothing is lost -- it is only postponed to a machine that has the
        # time for it.
        if historical:
            logger.info(
                "detect_and_sync_movements: %s historical documents disabled: "
                "downloading %d recent, deferred %d still pending",
                rol, len(recent), len(historical),
            )
        return recent

    # Newest first, explicitly. This used to rely on the order
    # persist_from_detail happened to return; it was right by accident, and a
    # reordering upstream would silently start fetching the three OLDEST.
    historical.sort(
        key=lambda d: (d.document_date is not None, d.document_date),
        reverse=True,
    )
    kept = historical[:cap]
    deferred = len(historical) - len(kept)
    if deferred:
        logger.info(
            "detect_and_sync_movements: %s document cap active (DOC_MAX_PER_CASE=%d): "
            "downloading %d (%d recent + %d historical), deferred %d still pending",
            rol, cap, len(recent) + len(kept), len(recent), len(kept), deferred,
        )
    return recent + kept


# ---------------------------------------------------------------------------
# normalize_cell: single normalisation point used by ALL natural_key helpers
# ---------------------------------------------------------------------------

def normalize_cell(s: str) -> str:
    """Strip, collapse whitespace, and casefold a cell string from PJUD HTML.

    PJUD table cells are frequently padded with multiple spaces and mixed case.
    Normalising before hashing ensures consistent natural_keys across syncs.
    """
    return re.sub(r"\s+", " ", s.strip()).casefold()


# ---------------------------------------------------------------------------
# natural_key functions — one per entity type
# ---------------------------------------------------------------------------

def litigante_natural_key(lit: Any) -> str:
    """Derive a stable 64-char hex key for a PJUDLitigante.

    Key strategy (ADR-002):
    - If RUT is present: sha256(normalize(rut) | normalize(participante))
      — includes participante so the same RUT in different roles is distinct.
    - Fallback (no RUT): sha256(normalize(participante) | normalize(nombre))
    """
    rut = normalize_cell(lit.rut)
    participante = normalize_cell(lit.participante)
    nombre = normalize_cell(lit.nombre)

    if rut:
        raw = f"{rut}|{participante}"
    else:
        raw = f"{participante}|{nombre}"

    return hashlib.sha256(raw.encode()).hexdigest()


def exhorto_natural_key(exh: Any) -> str:
    """Derive a stable 64-char hex key for a PJUDExhorto.

    Key: sha256(normalize(rol_origen) | normalize(rol_destino) | normalize(tipo_exhorto))
    """
    raw = "|".join([
        normalize_cell(exh.rol_origen),
        normalize_cell(exh.rol_destino),
        normalize_cell(exh.tipo_exhorto),
    ])
    return hashlib.sha256(raw.encode()).hexdigest()


def notificacion_natural_key(notif: Any) -> str:
    """Derive a stable 64-char hex key for a PJUDNotificacion.

    Volatile fields (estado_notif, obs_fallida) are excluded from the key so
    that a state change updates the existing row instead of inserting a new one.
    Key: sha256(rol | tipo_notif | fecha_tramite | tipo_participante | nombre | tramite)
    """
    raw = "|".join([
        normalize_cell(notif.rol),
        normalize_cell(notif.tipo_notif),
        normalize_cell(notif.fecha_tramite),
        normalize_cell(notif.tipo_participante),
        normalize_cell(notif.nombre),
        normalize_cell(notif.tramite),
    ])
    return hashlib.sha256(raw.encode()).hexdigest()


def escrito_natural_key(escrito: Any) -> str:
    """Derive a stable 64-char hex key for a PJUDEscrito (row hash).

    All cell values (including boolean flags) are normalised and joined.
    """
    raw = "|".join([
        normalize_cell(escrito.fecha_ingreso),
        normalize_cell(escrito.tipo_escrito),
        normalize_cell(escrito.solicitante),
        str(escrito.tiene_documento),
        str(escrito.tiene_anexo),
    ])
    return hashlib.sha256(raw.encode()).hexdigest()


# ---------------------------------------------------------------------------
# EntitySyncSpec — configuration object for the generic _sync_entities engine
# ---------------------------------------------------------------------------

@dataclass
class EntitySyncSpec:
    """Configuration for one entity type in the generic _sync_entities engine (ADR-001).

    Encodes the per-entity differences as data so the engine loop is written
    once and shared across all entity types.  Adding a new entity type later
    is a new EntitySyncSpec instance, not a new sync_* method.
    """

    model: type                              # SQLAlchemy model class
    entity_type: str                         # "litigante", "notificacion", etc.
    natural_key_fn: Callable[[Any], str]     # (pjud_item) -> 64-char hex key
    to_model_fields: Callable[[Any, int], dict]  # (pjud_item, case_id) -> field dict
    creates_alert: bool = False
    notify: bool = False
    updatable_fields: List[str] = field(default_factory=list)
    # Fields NOT in the natural_key that should be refreshed on the existing row.

    # Slice 2: alert content and notification dispatch wiring
    alert_title_fn: Optional[Callable] = None    # (case, row) -> str
    alert_message_fn: Optional[Callable] = None  # (case, row) -> str
    notify_fn_name: str = ""                     # method name on NotificationService
    event: str = ""                              # webhook event string
    priority: int = 0                            # drain order within shared budget


def _parse_date_for_entity(date_str: Optional[str]) -> Optional[datetime]:
    """Parse a DD/MM/YYYY date string into a datetime (None if blank/invalid)."""
    if not date_str:
        return None
    try:
        return datetime.strptime(date_str, "%d/%m/%Y")
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Spec instances — all Slice 1b with creates_alert=False, notify=False
# ---------------------------------------------------------------------------

SPEC_LITIGANTE = EntitySyncSpec(
    model=CaseLitigante,
    entity_type="litigante",
    natural_key_fn=litigante_natural_key,
    to_model_fields=lambda item, case_id: {
        "case_id": case_id,
        "participante": item.participante,
        "rut": item.rut,
        "persona_type": item.persona_type,
        "nombre": item.nombre,
    },
    # ADR-004: litigantes are SILENT — no alert, no notification, ever.
    creates_alert=False,
    notify=False,
)

SPEC_NOTIFICACION = EntitySyncSpec(
    model=CaseNotificacion,
    entity_type="notificacion",
    natural_key_fn=notificacion_natural_key,
    to_model_fields=lambda item, case_id: {
        "case_id": case_id,
        "rol": item.rol,
        "estado_notif": item.estado_notif,
        "tipo_notif": item.tipo_notif,
        "fecha_tramite": _parse_date_for_entity(item.fecha_tramite),
        "tipo_participante": item.tipo_participante,
        "nombre": item.nombre,
        "tramite": item.tramite,
        "obs_fallida": item.obs_fallida,
    },
    creates_alert=True,  # Slice 2: flipped from False
    notify=True,         # Slice 2: flipped from False
    updatable_fields=["estado_notif", "obs_fallida"],
    alert_title_fn=lambda case, row: f"Nueva notificación en {case.rol}",
    alert_message_fn=lambda case, row: f"{row.tipo_notif}: {row.nombre}",
    notify_fn_name="notify_new_notificacion",
    event="notificacion.created",
    priority=1,
)

SPEC_ESCRITO = EntitySyncSpec(
    model=CaseEscrito,
    entity_type="escrito",
    natural_key_fn=escrito_natural_key,
    to_model_fields=lambda item, case_id: {
        "case_id": case_id,
        "fecha_ingreso": _parse_date_for_entity(item.fecha_ingreso),
        "tipo_escrito": item.tipo_escrito,
        "solicitante": item.solicitante,
        "tiene_documento": item.tiene_documento,
        "tiene_anexo": item.tiene_anexo,
        "doc_token": item.doc_token,
    },
    creates_alert=True,  # Slice 2: flipped from False
    notify=True,         # Slice 2: flipped from False
    updatable_fields=["doc_token"],
    alert_title_fn=lambda case, row: f"Nuevo escrito en {case.rol}",
    alert_message_fn=lambda case, row: f"{row.tipo_escrito}: {row.solicitante}",
    notify_fn_name="notify_new_escrito",
    event="escrito.created",
    priority=2,
)

SPEC_EXHORTO = EntitySyncSpec(
    model=CaseExhorto,
    entity_type="exhorto",
    natural_key_fn=exhorto_natural_key,
    to_model_fields=lambda item, case_id: {
        "case_id": case_id,
        "rol_origen": item.rol_origen,
        "tipo_exhorto": item.tipo_exhorto,
        "rol_destino": item.rol_destino,
        "fecha_ordena": _parse_date_for_entity(item.fecha_ordena),
        "fecha_ingreso": _parse_date_for_entity(item.fecha_ingreso),
        "tribunal_destino": item.tribunal_destino,
        "estado": item.estado,
    },
    creates_alert=True,  # Slice 2: flipped from False
    notify=True,         # Slice 2: flipped from False
    updatable_fields=["estado"],
    alert_title_fn=lambda case, row: f"Nuevo exhorto en {case.rol}",
    alert_message_fn=lambda case, row: (
        f"{row.tipo_exhorto}: {row.rol_destino} → {row.tribunal_destino}"
    ),
    notify_fn_name="notify_new_exhorto",
    event="exhorto.created",
    priority=3,
)


# ---------------------------------------------------------------------------
# Generic _sync_entities engine
# ---------------------------------------------------------------------------

def _sync_entities(
    db: Session,
    case_id: int,
    scraped_list: list,
    spec: EntitySyncSpec,
    *,
    case: Optional[Any] = None,
    lawyer: Optional[Any] = None,
    webhooks: Optional[list] = None,
    notification_svc: Optional[Any] = None,
    budget: Optional[NotifyBudget] = None,
    loaded: Optional[list] = None,
) -> list:
    """Upsert a list of scraped PJUD entity objects for a given case.

    Performs a SELECT-then-INSERT per item keyed on (case_id, natural_key).
    Existing rows have their spec.updatable_fields refreshed.  Idempotent
    when data is unchanged.

    DOES NOT COMMIT — callers are responsible for the surrounding transaction.

    Slice 2 keyword args (all optional — backward compatible):
        case            Case ORM row; required for alert creation.
        lawyer          Lawyer ORM row; required for alert creation.
        webhooks        Active Webhook list; forwarded to the notify method.
        notification_svc NotificationService instance; required for dispatch.
        budget          Shared NotifyBudget; gates notification dispatch (ADR-005).
                        Alerts are ALWAYS created when spec.creates_alert=True;
                        only the email/webhook dispatch is budget-gated.

    Alert creation is skipped when case or lawyer is None (safe for callers that
    only need storage and omit the notification context).

    ``loaded`` (optional out-parameter) receives every row the case had BEFORE
    this upsert (the batch prefetch), so the tribunal reconciliation needs no
    query of its own.

    Returns:
        List of (row, is_new) tuples — one per input item.
        is_new=True only for genuine inserts; an updatable-field refresh on an
        existing row yields is_new=False.
    """
    results: list = []
    alerts_created = 0
    dispatched = 0

    # Batch the existence check: ONE SELECT for all of this case's existing rows,
    # keyed by natural_key, instead of a query per scraped item (N+1 → 1). A case
    # with dozens of entities otherwise pays dozens of proxy round-trips right here;
    # this collapses them into a single query.
    existing_by_key = {
        row.natural_key: row
        for row in db.query(spec.model)
        .filter(spec.model.case_id == case_id)
        .all()
    }
    if loaded is not None:
        loaded.extend(existing_by_key.values())

    for item in scraped_list:
        key = spec.natural_key_fn(item)
        existing = existing_by_key.get(key)
        if existing:
            if spec.updatable_fields:
                fields = spec.to_model_fields(item, case_id)
                for col in spec.updatable_fields:
                    if col in fields:
                        setattr(existing, col, fields[col])
                # No per-item flush — dirty rows are flushed once after the loop
                # (and by the caller's commit). A per-row flush reintroduced a
                # round-trip per entity, the other half of the N+1.
            results.append((existing, False))
            continue

        # New row — insert and assign PK within the outer transaction
        fields = spec.to_model_fields(item, case_id)
        fields["natural_key"] = key
        fields["created_at"] = datetime.utcnow()
        row = spec.model(**fields)
        db.add(row)
        db.flush()  # assign row.id — needed for the Alert below
        # Keep the map consistent so a duplicate natural_key later in this same
        # batch resolves to the just-inserted row instead of a second INSERT.
        existing_by_key[key] = row

        # Slice 2: create Alert when spec.creates_alert and context is available.
        # Guard: silently skip when case/lawyer is absent (backward compat for
        # storage-only callers that never pass notification context).
        alert = None
        if spec.creates_alert and case is not None and lawyer is not None:
            title = (
                spec.alert_title_fn(case, row)
                if spec.alert_title_fn
                else f"Nuevo {spec.entity_type} detectado"
            )
            message = (
                spec.alert_message_fn(case, row)
                if spec.alert_message_fn
                else ""
            )
            alert = Alert(
                lawyer_id=lawyer.id,
                case_id=case_id,
                entity_type=spec.entity_type,
                entity_id=row.id,
                type=f"new_{spec.entity_type}",
                title=title,
                message=message,
                created_at=datetime.utcnow(),
            )
            db.add(alert)
            db.flush()
            alerts_created += 1

        # Slice 2: dispatch notification when budget allows.
        # Alerts are already persisted above; only DISPATCH is budget-gated.
        if (
            alert is not None
            and spec.notify
            and notification_svc is not None
            and budget is not None
            and not budget.exhausted()
        ):
            try:
                notify_fn = getattr(notification_svc, spec.notify_fn_name)
                notify_fn(case, row, lawyer, webhooks or [], alert)
            except Exception as exc:  # noqa: BLE001
                logger.error(
                    "Failed to dispatch %s notification for entity %s (case_id=%s): %s",
                    spec.entity_type, row.id, case_id, exc,
                )
            budget.decrement()
            dispatched += 1

        results.append((row, True))

    # Single flush for any deferred field updates so rows are persisted before the
    # caller commits (preserves the pre-batching "flushed before return" contract).
    db.flush()

    # Cap-reached warning when the budget prevented some dispatches.
    if spec.notify and alerts_created > dispatched:
        skipped = alerts_created - dispatched
        logger.warning(
            "Notification cap reached in _sync_entities "
            "(entity_type=%s, case_id=%s): dispatched %d of %d, skipped %d.",
            spec.entity_type, case_id, dispatched, alerts_created, skipped,
        )

    return results


# ---------------------------------------------------------------------------
# Convenience wrappers — one per entity type
# ---------------------------------------------------------------------------

def upsert_litigantes(
    db: Session, case_id: int, items: list
) -> list:
    """Upsert PJUDLitigante objects for a case. Returns [(row, is_new), ...]."""
    return _sync_entities(db, case_id, items, SPEC_LITIGANTE)


def upsert_notificaciones(
    db: Session, case_id: int, items: list
) -> list:
    """Upsert PJUDNotificacion objects for a case. Returns [(row, is_new), ...]."""
    return _sync_entities(db, case_id, items, SPEC_NOTIFICACION)


def upsert_escritos(
    db: Session, case_id: int, items: list
) -> list:
    """Upsert PJUDEscrito objects for a case. Returns [(row, is_new), ...]."""
    return _sync_entities(db, case_id, items, SPEC_ESCRITO)


def upsert_exhortos(
    db: Session, case_id: int, items: list
) -> list:
    """Upsert PJUDExhorto objects for a case. Returns [(row, is_new), ...]."""
    return _sync_entities(db, case_id, items, SPEC_EXHORTO)


def sync_case_detail(db: Session, case_id: int, detail: Any) -> dict:
    """Persist all entity types for a case detail in a single atomic commit.

    Calls the four upsert_* helpers (each flush-only) and commits once at the
    end so litigantes, notificaciones, escritos, and exhortos for a case all
    persist atomically.  If any upsert raises, no entities for this case are
    committed (the caller's SQLAlchemy transaction rolls back on exception).

    Args:
        db:      Active SQLAlchemy session.
        case_id: Primary key of the Case row to associate entities with.
        detail:  PJUDCaseDetail returned by the scraper.

    Returns:
        Dict with new-row counts per entity type, e.g.
        {"litigantes_new": 3, "notificaciones_new": 0, ...}
    """
    lit_results = upsert_litigantes(db, case_id, detail.litigantes)
    notif_results = upsert_notificaciones(db, case_id, detail.notificaciones)
    escrito_results = upsert_escritos(db, case_id, detail.escritos)
    exhorto_results = upsert_exhortos(db, case_id, detail.exhortos)
    db.commit()
    return {
        "litigantes_new": sum(1 for _, is_new in lit_results if is_new),
        "notificaciones_new": sum(1 for _, is_new in notif_results if is_new),
        "escritos_new": sum(1 for _, is_new in escrito_results if is_new),
        "exhortos_new": sum(1 for _, is_new in exhorto_results if is_new),
    }


def clear_patrocinio_if_firm_litigante(db: Session, case: Case) -> bool:
    """Clear ``patrocinio_pendiente`` once a firm abogado litigante shows up (S17).

    True when the flag was cleared. Flush-only; the caller owns the commit. A firm abogado is an
    AB./AP. litigante whose RUT is an active internal ``Lawyer`` (same rule as the alert fan-out).
    """
    if not case.patrocinio_pendiente:
        return False
    from app.services.lawyer_roster import ALL_ABOGADO

    ruts = {
        normalize_rut(r)
        for (r,) in db.query(CaseLitigante.rut)
        .filter(CaseLitigante.case_id == case.id, CaseLitigante.participante.in_(list(ALL_ABOGADO)))
        .all()
        if r
    }
    if not ruts:
        return False
    firm = {normalize_rut(r) for (r,) in db.query(Lawyer.rut).filter(Lawyer.is_active.is_(True)).all() if r}
    if not (ruts & firm):
        return False
    case.patrocinio_pendiente = False
    db.flush()
    return True


def contar_duplicados_incorporadas(db: Session) -> list:
    """Read-only prod check: ``[(pending_case_id, other_case_id)]`` pairs sharing one identity
    (rol, court, Principal/empty cuaderno) where one side is ``patrocinio_pendiente``."""
    principal = ("", "principal")
    ident = func.lower(func.coalesce(Case.procedure, ""))
    pending = (
        db.query(Case.id, Case.rol, Case.court_id)
        .filter(Case.patrocinio_pendiente.is_(True), ident.in_(principal))
        .all()
    )
    pairs = []
    for pid, rol, court_id in pending:
        others = (
            db.query(Case.id)
            .filter(Case.rol == rol, Case.court_id == court_id, Case.id != pid, ident.in_(principal))
            .order_by(Case.id)
            .all()
        )
        pairs.extend((pid, oid) for (oid,) in others)
    return sorted(pairs)


class SyncService:
    """
    Synchronize scraped PJUD data with local database.
    
    Usage:
        sync = SyncService(db)
        result = sync.sync_cases(lawyer_id, scraped_cases, competencia="civil")
    """
    
    def __init__(self, db: Session):
        self.db = db
        # Per-instance court cache (ADR: batch N+1 fix). SyncService is
        # instantiated fresh per sync run at every call site, so this is
        # effectively "per sync run" without needing an explicit reset hook.
        self._court_cache: dict = {}
    
    def sync_cases(
        self,
        lawyer_id: int,
        scraped_cases: List[ScrapedCase],
        competencia: str = "civil",
        year: Optional[str] = None,
        triggered_by: str = "manual",
        listing_complete: bool = True,
    ) -> SyncResult:
        """
        Sync a list of scraped cases to the database.
        
        Args:
            lawyer_id: The lawyer who owns these cases
            scraped_cases: List of cases from PJUD scraper
            competencia: civil, laboral, or penal
            year: Optional year filter
            triggered_by: manual, scheduled, or webhook
            listing_complete: False when PJUD cut the listing short. The
                listing fingerprint covers ALL rows of a ROL, so a cut listing
                could hand it an incomplete set that looks complete and
                fabricate a "change" on the next pass: when False the
                fingerprint experiment records nothing. The sync itself is
                unaffected.
        
        Returns:
            SyncResult with counts of what was synced
        """
        # Resolve the firm's canonical owner BEFORE touching any row: a
        # misconfigured FIRM_LAWYER_RUT must leave nothing persisted (not even
        # the SyncHistory record below). Imported here to avoid a module-level
        # cycle (app.api.deps -> services).
        from app.api.deps import firm_lawyer_id

        owner_id = firm_lawyer_id(self.db)

        # Create sync history record
        sync_record = SyncHistory(
            lawyer_id=lawyer_id,
            competencia=competencia,
            year=year,
            started_at=datetime.utcnow(),
            triggered_by=triggered_by,
        )
        self.db.add(sync_record)
        self.db.flush()

        result = SyncResult(cases_total=len(scraped_cases))

        # N+1 fix: pre-load the existing cases in ONE query (chunked IN) instead
        # of one SELECT per scraped case.
        #
        # Keyed on the case IDENTITY (rol, court_id, procedure) across ALL
        # owners, not on the syncing lawyer: ``Case.lawyer_id`` is the firm's
        # canonical owner (Approach C) and per-lawyer attribution lives in
        # ``case_lawyer_source``, so lawyer B syncing a causa lawyer A already
        # created must find A's row instead of creating a second one. The same
        # ROL in another court, or in another cuaderno (Principal / Medida
        # prejudicial), is a different causa (uq_cases_identity). competencia is
        # deliberately NOT part of the filter: a case can exist under a
        # different competencia than the one being synced right now and must
        # still be matched/updated, not duplicated.
        #
        # Matching never reads Case.assigned_lawyer_id / effective_lawyer_id
        # (see app.api.v1.asignacion) and updates never write Case.lawyer_id,
        # so reassigning a causa to another internal lawyer cannot make the
        # next sync miss it and re-create it.
        existing_by_identity = self._load_cases_by_identity(
            {s.rol.strip().upper() for s in scraped_cases}
        )

        # Listing-fingerprint seam. _upsert_case runs once per listing ROW but
        # the fingerprint is about the SET of rows of a ROL, so the grouping is
        # done HERE, once, over the whole listing and BEFORE the chunk loop:
        # it cannot depend on chunk boundaries, on retries of a chunk, or on
        # which row a chunk happens to hold. None = do not observe (partial
        # listing). See SyncService._observe_listing_fingerprint.
        listing_rows_by_rol: Optional[dict] = None
        if listing_complete:
            listing_rows_by_rol = {}
            for scraped in scraped_cases:
                listing_rows_by_rol.setdefault(scraped.rol.strip().upper(), []).append(scraped)

        # Chunked commits (resilience): a lawyer with a large caseload (e.g.
        # ~2085 cases) synced over the Mac's Cloud SQL Auth Proxy can hit a
        # dropped connection mid-commit if everything is committed in one
        # shot at the end. Committing every SYNC_COMMIT_CHUNK_SIZE processed
        # cases bounds the blast radius of a drop to at most one chunk
        # instead of the whole batch, plus one final commit that finalizes
        # the SyncHistory record.
        chunk_size = max(1, settings.SYNC_COMMIT_CHUNK_SIZE)
        total = len(scraped_cases)

        # expire_on_commit gotcha: the default Session expires every
        # persistent object on commit. With chunked interim commits that
        # would expire self._court_cache's Court objects and the
        # existing_by_identity Case objects pre-loaded above — the next attribute
        # access on a cache/map hit (e.g. `court.id`) would trigger a reload
        # SELECT, silently reintroducing the N+1 pattern across chunk
        # boundaries. Disable it for the duration of this sync run only
        # (restored in `finally`) so cached/pre-loaded objects survive
        # interim commits without a reload.
        original_expire_on_commit = self.db.expire_on_commit
        self.db.expire_on_commit = False
        try:
            for start in range(0, total, chunk_size):
                chunk = scraped_cases[start : start + chunk_size]

                def _process_chunk(chunk=chunk):
                    chunk_new = 0
                    chunk_updated = 0
                    chunk_year_skipped = 0
                    chunk_errors: List[str] = []
                    touched_cases: List[Case] = []
                    for scraped in chunk:
                        # Year floor: never CREATE a case older than DETAIL_MIN_YEAR
                        # (the firm only works 2021+). Existing rows still update
                        # (harmless); only brand-new pre-2021 ROLs are skipped so the
                        # worker stops re-ingesting the very cases the cleanup removed.
                        if not rol_year_ok(scraped.rol) and not self._identity_exists(
                            scraped, existing_by_identity
                        ):
                            chunk_year_skipped += 1
                            continue
                        try:
                            case, is_new = self._upsert_case(
                                owner_id, scraped, competencia, existing_by_identity,
                                listing_rows_by_rol=listing_rows_by_rol,
                            )
                            touched_cases.append(case)
                            if is_new:
                                chunk_new += 1
                            else:
                                chunk_updated += 1
                        except Exception as e:
                            chunk_errors.append(f"Error syncing {scraped.rol}: {str(e)}")
                    self._record_case_lawyer_sightings(lawyer_id, touched_cases)
                    return chunk_new, chunk_updated, chunk_year_skipped, chunk_errors

                (
                    chunk_new,
                    chunk_updated,
                    chunk_year_skipped,
                    chunk_errors,
                ) = self._commit_with_retry(
                    _process_chunk, caches=(existing_by_identity, self._court_cache)
                )
                result.cases_new += chunk_new
                result.cases_updated += chunk_updated
                result.cases_year_skipped += chunk_year_skipped
                result.errors.extend(chunk_errors)

            # Reconcile: every case the listing produced must land in exactly one
            # bucket. `unaccounted` is the one that matters -- a case neither
            # created, updated, year-skipped nor errored vanished silently, and
            # that is the leak behind the cases whose caratulado is a client of
            # the firm. Zero means the listing is fully persisted.
            logger.info(
                "LISTING_RECONCILE lawyer=%s competencia=%s scraped=%d new=%d "
                "updated=%d year_skipped=%d errors=%d unaccounted=%d",
                lawyer_id, competencia, result.cases_total, result.cases_new,
                result.cases_updated, result.cases_year_skipped,
                len(result.errors), result.cases_unaccounted,
            )

            def _finalize_sync_record():
                # Guards the (rare) case where this is the very first commit
                # of the whole run (e.g. zero scraped_cases -> no chunks
                # above) and a prior failed attempt's rollback expunged the
                # still-uncommitted sync_record — re-attach before re-setting.
                self.db.add(sync_record)
                sync_record.cases_found = result.cases_total
                sync_record.cases_new = result.cases_new
                sync_record.cases_updated = result.cases_updated
                sync_record.complete(
                    status="completed" if not result.errors else "partial",
                    error="; ".join(result.errors) if result.errors else None,
                )

            self._commit_with_retry(_finalize_sync_record)
        finally:
            self.db.expire_on_commit = original_expire_on_commit

        return result

    def _record_case_lawyer_sightings(self, lawyer_id: int, cases: List[Case]) -> None:
        """Record that ``lawyer_id`` saw ``cases`` in their live list.

        Bulk, same semantics as ``IngestService._bulk_upsert_case_lawyer_source``:
        ONE SELECT for the existing rows, the missing ones added, ``last_seen_at``
        refreshed on the rest. Flush-only; runs inside the chunk's transaction.
        Cases are flushed first so freshly created ones have an id; ``cases`` is
        rebuilt by every (re)application of the chunk, so nothing stale is held
        across a ``_commit_with_retry`` rollback.
        """
        if not cases:
            return
        self.db.flush()
        case_ids = list(dict.fromkeys(c.id for c in cases))
        seen_at = datetime.utcnow()
        existing = {
            row.case_id: row
            for row in self.db.query(CaseLawyerSource).filter(
                CaseLawyerSource.lawyer_id == lawyer_id,
                CaseLawyerSource.case_id.in_(case_ids),
            )
        }
        missing = []
        for case_id in case_ids:
            row = existing.get(case_id)
            if row is None:
                missing.append(
                    CaseLawyerSource(
                        case_id=case_id,
                        lawyer_id=lawyer_id,
                        first_seen_at=seen_at,
                        last_seen_at=seen_at,
                    )
                )
            else:
                row.last_seen_at = seen_at
        if missing:
            self.db.add_all(missing)

    def _commit_with_retry(self, work_fn: Callable[[], T], caches: Tuple[dict, ...] = ()) -> T:
        """(Re)apply ``work_fn()`` and commit, retrying on OperationalError.

        A dropped Cloud SQL Auth Proxy connection during a long commit
        surfaces as ``sqlalchemy.exc.OperationalError`` (e.g. "server closed
        the connection unexpectedly"). ``pool_pre_ping=True`` (see
        ``app.core.database``) discards the dead connection and grabs a
        fresh one from the pool before the retry.

        Why ``work_fn`` is redone on every attempt (not just the bare
        commit): ``self.db.rollback()`` undoes everything pending in the
        transaction — any ORM object that was only "pending" (added +
        flushed but never committed) is expunged from the session, and any
        already-persistent object touched in this transaction is expired.
        A blind retry of ``self.db.commit()`` alone would therefore commit
        nothing (the work was wiped by the rollback). Because case/court
        upserts and the SyncHistory field assignments are idempotent, redoing
        ``work_fn()`` before each retry is always safe.

        ``caches`` are dicts (e.g. ``existing_by_rol``, ``self._court_cache``)
        that ``work_fn`` may mutate in place (inserting newly created rows so
        a later item in the same unit — or a later chunk — resolves to them
        instead of re-querying/re-creating). They are snapshotted before each
        attempt and restored verbatim on failure, so a partially-applied
        failed attempt never leaves a stale (expunged) entry behind for the
        redo to trip over.

        Only OperationalError is retried — any other exception (e.g. a
        genuine integrity/programming error) propagates immediately without
        a retry, since it is not a transient connectivity issue.
        """
        max_attempts = max(1, settings.SYNC_COMMIT_MAX_RETRIES)
        for attempt in range(1, max_attempts + 1):
            snapshots = [dict(cache) for cache in caches]
            try:
                result = work_fn()
                self.db.commit()
                return result
            except OperationalError:
                self.db.rollback()
                for cache, snapshot in zip(caches, snapshots):
                    cache.clear()
                    cache.update(snapshot)
                if attempt >= max_attempts:
                    raise
                logger.warning(
                    "sync_cases: commit attempt %d/%d failed with "
                    "OperationalError, retrying after rollback",
                    attempt,
                    max_attempts,
                )
    
    def get_last_sync(self, lawyer_id: int, competencia: str) -> Optional[SyncHistory]:
        """Get the last successful sync for a lawyer/competencia."""
        return self.db.query(SyncHistory).filter(
            and_(
                SyncHistory.lawyer_id == lawyer_id,
                SyncHistory.competencia == competencia,
                SyncHistory.status.in_(["completed", "partial"]),
            )
        ).order_by(SyncHistory.completed_at.desc()).first()
    
    def last_sync_age_hours(self, lawyer_id: int, competencia: str) -> Optional[float]:
        """Hours since the last successful sync, or None if there is none.

        Read-only helper for logging WHY ``needs_sync`` said no; it never feeds
        the decision itself.
        """
        last_sync = self.get_last_sync(lawyer_id, competencia)
        if not last_sync or not last_sync.completed_at:
            return None
        return (datetime.utcnow() - last_sync.completed_at).total_seconds() / 3600.0

    def needs_sync(self, lawyer_id: int, competencia: str, max_age_hours: int = 4) -> bool:
        """Check if a sync is needed based on last sync time."""
        last_sync = self.get_last_sync(lawyer_id, competencia)
        if not last_sync or not last_sync.completed_at:
            return True
        
        age = datetime.utcnow() - last_sync.completed_at
        return age.total_seconds() > (max_age_hours * 3600)
    
    def sync_movements(
        self,
        case_id: int,
        scraped_movements: List[ScrapedMovement],
        *,
        budget: Optional[NotifyBudget] = None,
        notification_svc: Optional[NotificationService] = None,
        silent: bool = False,
        loaded: Optional[list] = None,
    ) -> Tuple[int, int]:
        """Sync movements for a case, detecting new ones.

        ``loaded`` (optional out-parameter) receives every Movement row the case
        had BEFORE this upsert (the batch prefetch), for the tribunal
        reconciliation.

        ``silent=True`` stores the movements but creates no Alert and sends no
        notification: used for the INITIAL load of a case whose historic
        movements must not alert (Sysgal incorporation). Later syncs use the
        default and alert as usual.

        Args:
            case_id: Database case ID.
            scraped_movements: Movements from PJUD scraper.
            budget: Optional shared NotifyBudget (ADR-005).  When provided, the
                    caller's budget is drained instead of a local one.  When
                    omitted (existing callers), a fresh local budget is created
                    from settings.NOTIFY_MAX_PER_SYNC — backward compatible.
            notification_svc: Optional shared NotificationService. New-movement
                    emails accumulate in it and go out as ONE digest per lawyer
                    when its owner flushes/closes it (the sync batch does).
                    When omitted, a local one is used and flushed before this
                    method returns, so no email is ever left behind.

        Returns:
            Tuple of (new_count, alert_count).

        Recipient resolution (Approach C, ADR-005): fans out to every
        abogado-of-record litigante on the case via
        ``resolve_case_alert_recipients`` — one Alert + one notification
        dispatch per recipient, de-duped by lawyer id (a lawyer appearing
        under two litigante rows still gets exactly one delivery). Falls
        back to the case's existing owner lawyer (``case.lawyer_id``) when
        no internal recipient resolves yet (bootstrap window before
        litigantes are scraped, or only opposing/external counsel present)
        so an alert is never silently dropped. ``NotifyBudget`` is drained
        per DISPATCH (i.e. per recipient), not per case/movement.
        """
        new_count = 0
        alert_count = 0
        notify_dispatched = 0

        case = self.db.query(Case).filter(Case.id == case_id).first()
        if not case:
            return 0, 0

        # Hoist recipient resolution + active-Webhook queries outside the
        # per-movement loop (constant for the whole call → removes O(N)
        # round-trips).
        from app.services.lawyer_roster import resolve_case_alert_recipients

        recipients = [] if silent else resolve_case_alert_recipients(self.db, case)
        if not recipients and not silent:
            # Business-purpose fallback (who gets notified), so it follows the
            # asignación-por-nivel override — unlike existing_by_rol above,
            # which must stay on lawyer_id.
            fallback_lawyer = (
                self.db.query(Lawyer).filter(Lawyer.id == case.effective_lawyer_id).first()
            )
            recipients = [fallback_lawyer] if fallback_lawyer else []

        recipient_webhooks: dict = {}
        for recipient in recipients:
            recipient_webhooks[recipient.id] = self.db.query(Webhook).filter(
                Webhook.lawyer_id == recipient.id,
                Webhook.is_active == True,  # noqa: E712
            ).all()

        # Use the caller's shared budget or create a local one (backward compat).
        _budget = budget if budget is not None else NotifyBudget.from_settings()

        # Batch the per-movement existence check (N+1 → 1): one SELECT for all of
        # this case's existing movements, keyed by (folio, description) to match
        # _upsert_movement's lookup, instead of a query per scraped movement. A case
        # with dozens of movements otherwise pays a proxy round-trip on each.
        existing_movements = {
            (m.folio, m.description): m
            for m in self.db.query(Movement)
            .filter(Movement.case_id == case_id)
            .all()
        }
        if loaded is not None:
            loaded.extend(existing_movements.values())
        # S8.1: every row inserted now is the case's history, not a new movement,
        # when the case had nothing stored (its first load) or on the silent
        # initial load. Read from the map above: no extra query.
        es_historial = silent or not existing_movements

        # One service for every movement of this call (it used to be a new one
        # per movement). Emails accumulate in it; if we own it, it is flushed
        # and closed right after the loop. Deliberately NOT in a ``finally``:
        # if the loop raises, the caller rolls the movements back and a digest
        # must not announce movements that were never persisted.
        owns_svc = notification_svc is None
        svc = notification_svc
        for scraped in scraped_movements:
            movement, is_new = self._upsert_movement(
                case_id, scraped, existing_by_key=existing_movements,
                es_historial=es_historial,
            )
            if movement is None:
                continue
            if is_new:
                new_count += 1
                for recipient in recipients:
                    # Alert is always persisted; only DISPATCH is budget-gated.
                    alert = self._create_movement_alert(case, movement, recipient.id)
                    if not alert:
                        continue
                    alert_count += 1
                    if _budget.exhausted():
                        # The budget caps WEBHOOKS (a real HTTP POST per event).
                        # The digest is one email per lawyer however many
                        # movements it carries, so it still counts this one.
                        try:
                            if svc is None:
                                svc = NotificationService(self.db)
                            svc.accumulate_movement(
                                alert, case, movement, recipient
                            )
                        except Exception as exc:
                            logger.error(
                                "Failed to queue movement digest entry for "
                                "alert %s: %s", alert.id, exc,
                            )
                    else:
                        try:
                            if svc is None:
                                svc = NotificationService(self.db)
                            svc.notify_new_movement(
                                alert, case, movement, recipient,
                                recipient_webhooks[recipient.id],
                            )
                        except Exception as exc:
                            logger.error(
                                "Failed to dispatch notification for alert on "
                                "case %s movement %s recipient %s: %s",
                                case.id, movement.id, recipient.id, exc,
                            )
                        # Count every attempt (success or error) toward the cap.
                        _budget.decrement()
                        notify_dispatched += 1

        if owns_svc and svc is not None:
            svc.close()  # flushes the digest, then releases SMTP; never raises

        # Emit a warning when the cap prevented some dispatches.
        if alert_count > notify_dispatched:
            skipped = alert_count - notify_dispatched
            logger.warning(
                "Notification cap reached in sync_movements (case_id=%s): "
                "dispatched %d of %d notifications, skipped %d. "
                "Increase NOTIFY_MAX_PER_SYNC (currently %d) to raise the limit. "
                "(Webhooks only: the skipped movements still count in the digest.)",
                case_id,
                notify_dispatched,
                alert_count,
                skipped,
                _budget.remaining + notify_dispatched,  # original limit
            )

        # Derive last_movement_at from the case's ROWS, not from this list.
        #
        # This used to read ``scraped_movements[0]`` and only move forward,
        # which made the column depend on the order PJUD returned rows in AND
        # on this one scrape having seen everything. Neither holds:
        # ``_load_other_cuadernos`` appends another cuaderno's movements AFTER
        # the principal ones, so the newest is routinely not at index 0, and
        # several other paths (ingest, consulta) insert Movement rows without
        # ever coming through here. Measured on QA, 2.113 active cases carried
        # a last_movement_at OLDER than their own newest movement row.
        #
        # It is a decision input, not a label: deadline_engine compares it
        # against a semaforo override, poda decides what is prunable with it,
        # and lawyer_roster decides what is stale with it.
        #
        # Recomputing makes the invariant hold for every writer instead of
        # patching them one by one, and it costs NO extra query: the N+1 fix
        # above already prefetched every movement this case has, and
        # _upsert_movement keeps that map complete as it inserts. It runs even
        # for an empty scrape, so a case whose rows arrived through another
        # path is still corrected the next time this one runs.
        self._recompute_last_movement_at(case, existing_movements.values())

        self.db.commit()
        return new_count, alert_count

    @staticmethod
    def _recompute_last_movement_at(case: Case, movements: Iterable[Movement]) -> None:
        """Set ``case.last_movement_at`` to the newest date among ``movements``.

        ``movements`` is the case's COMPLETE set — the prefetched map from
        ``sync_movements``, which holds every row the case had plus every row
        just inserted — so no query is needed and the result equals
        ``max(movement_date)`` in the DB.

        Only writes when the value actually changes, so an unchanged case does
        not dirty the session. An empty set leaves the column alone: a sync
        never deletes movements, so "nothing here" means this scrape told us
        nothing, not that the case has no history.
        """
        dates = [m.movement_date for m in movements if m.movement_date is not None]
        if not dates:
            return
        newest = max(dates)
        if newest != case.last_movement_at:
            case.last_movement_at = newest

    @staticmethod
    def _identity_key(rol: str, court_id: int, procedure: Optional[str]) -> tuple:
        """Case identity, mirroring ``uq_cases_identity``: NULL and '' procedure are one."""
        return (rol, court_id, procedure or "")

    def _load_cases_by_identity(self, rols: Iterable[str]) -> dict:
        """{identity: Case} for every case whose ROL is in ``rols``, any owner.

        One SELECT per 500 ROLs. Legacy duplicates of one identity (T5 merges
        them) resolve to the lowest id, deterministically.
        """
        from app.models.sysgal_incorporacion import SysgalIncorporacion

        rol_list = sorted(set(rols))
        by_identity: dict = {}
        for start in range(0, len(rol_list), 500):
            batch = rol_list[start : start + 500]
            cases = (
                self.db.query(Case)
                .filter(Case.rol.in_(batch))
                .order_by(Case.id)
                .all()
            )
            # Principal cases incorporated from Sysgal (still pending or already cleared): one
            # query per batch, restricted to this batch's Principal case ids (no N+1).
            principal_ids = [c.id for c in cases if (c.procedure or "").lower() == "principal"]
            incorporated_ids = (
                {
                    cid
                    for (cid,) in self.db.query(SysgalIncorporacion.case_id)
                    .filter(SysgalIncorporacion.case_id.in_(principal_ids))
                    .all()
                }
                if principal_ids
                else set()
            )
            for c in cases:
                by_identity.setdefault(
                    self._identity_key(c.rol, c.court_id, c.procedure), c
                )
                if (c.procedure or "").lower() == "principal" and (
                    c.patrocinio_pendiente or c.id in incorporated_ids
                ):
                    # Incorporated from Sysgal ("Principal"); a listing row with an empty
                    # cuaderno is the same causa (migration 072 treats NULL/'' as Principal in
                    # ``_existing_case``), never a second row, before or after the flag clears.
                    by_identity.setdefault(self._pending_alias_key(c.rol, c.court_id), c)
        return by_identity

    @staticmethod
    def _pending_alias_key(rol: str, court_id: int) -> tuple:
        return ("__patrocinio_pendiente__", rol, court_id)

    def _identity_exists(self, scraped: ScrapedCase, existing_by_identity: dict) -> bool:
        """True when ``scraped`` already has a Case. Creates no court.

        Used by the year floor: a court that does not exist yet cannot own an
        existing case, and a skipped row must not leave a Court behind.
        """
        name = scraped.tribunal.strip()
        court = self._court_cache.get(name)
        if court is None:
            court = self.db.query(Court).filter(Court.name == name).first()
            if court is None:
                return False
            self._court_cache[name] = court
        rol = scraped.rol.strip().upper()
        key = self._identity_key(rol, court.id, scraped.cuaderno)
        if key in existing_by_identity:
            return True
        return (scraped.cuaderno or "").strip().lower() in ("", "principal") and (
            self._pending_alias_key(rol, court.id) in existing_by_identity
        )

    def _upsert_case(
        self,
        owner_id: int,
        scraped: ScrapedCase,
        competencia: str,
        existing_by_identity: dict,
        listing_rows_by_rol: Optional[dict] = None,
    ) -> Tuple[Case, bool]:
        """
        Insert or update a case.

        Args:
            owner_id: the firm's canonical lawyer id; owner of NEW cases.
                Existing rows keep whatever owner they have.
            existing_by_identity: pre-loaded map of
                {(rol, court_id, procedure): Case} across all owners (see
                sync_cases), built with ONE query instead of one per case.
                Mutated in place when a new case is created so a duplicate
                identity later in the same batch resolves to the just-created
                row (mirrors the old behavior, where the per-case flush let
                the next per-case query find it).
            listing_rows_by_rol: {normalized_rol: every listing row of that ROL
                in this pass} for the listing fingerprint; None skips it.

        Returns:
            Tuple of (case, is_new)
        """
        # Normalize ROL on write so DB values always match the uppercased form used
        # in rotation queries, preventing starvation from mixed-case PJUD responses.
        normalized_rol = scraped.rol.strip().upper()

        # Get or create court (the court is part of the identity)
        court = self._get_or_create_court(scraped.tribunal, competencia)

        # Find existing case by identity (from the pre-loaded map).
        identity = self._identity_key(normalized_rol, court.id, scraped.cuaderno)
        existing = existing_by_identity.get(identity)
        via_alias = False
        if existing is None and (scraped.cuaderno or "").strip().lower() in ("", "principal"):
            existing = existing_by_identity.get(self._pending_alias_key(normalized_rol, court.id))
            via_alias = existing is not None

        # Parse caratulado into plaintiff/defendant
        plaintiff, defendant = self._parse_caratulado(scraped.caratulado)
        
        # Parse fecha_ingreso
        filed_at = self._parse_date(scraped.fecha_ingreso)
        
        def _update(row: Case) -> Tuple[Case, bool]:
            row.court_id = court.id
            row.plaintiff = plaintiff
            row.defendant = defendant
            row.status = self._map_status(scraped.estado_cuaderno)
            # ``patrocinio_pendiente`` is NOT touched here (S17/L7): it is cleared only when a
            # firm abogado litigante is stored (``clear_patrocinio_if_firm_litigante``), so the
            # case never leaves its owner's scope in between. An alias match keeps the stored
            # identity (Principal) instead of renaming it to the listing's empty cuaderno.
            if not via_alias:
                row.procedure = scraped.cuaderno
            row.competencia = competencia
            if filed_at:
                row.filed_at = filed_at
            self._observe_listing_fingerprint(row, normalized_rol, listing_rows_by_rol)
            row.updated_at = datetime.utcnow()
            return row, False

        if existing:
            return _update(existing)
        else:
            # Create new case
            case = Case(
                lawyer_id=owner_id,
                court_id=court.id,
                rol=normalized_rol,
                plaintiff=plaintiff,
                defendant=defendant,
                status=self._map_status(scraped.estado_cuaderno),
                procedure=scraped.cuaderno,
                competencia=competencia,
                filed_at=filed_at,
                created_at=datetime.utcnow(),
                updated_at=datetime.utcnow(),
            )
            self._observe_listing_fingerprint(case, normalized_rol, listing_rows_by_rol)
            try:
                # SAVEPOINT: a concurrent sync may have created this identity
                # under the firm owner since the preload. The unique violation
                # then rolls back only this insert, not the whole chunk.
                with self.db.begin_nested():
                    self.db.add(case)
                    self.db.flush()  # Get the ID
            except IntegrityError:
                row = (
                    self.db.query(Case)
                    .filter(
                        Case.lawyer_id == owner_id,
                        Case.rol == normalized_rol,
                        Case.court_id == court.id,
                        func.coalesce(Case.procedure, "") == (scraped.cuaderno or ""),
                    )
                    .order_by(Case.id)
                    .first()
                )
                if row is None:
                    raise
                existing_by_identity[identity] = row
                return _update(row)
            # Make the just-created case visible to later scraped entries in
            # this same batch that share the same identity (duplicate guard).
            existing_by_identity[identity] = case
            return case, True
    
    def _observe_listing_fingerprint(
        self, case: Case, normalized_rol: str, listing_rows_by_rol: Optional[dict]
    ) -> None:
        """Record the fingerprint of the SET of listing rows (experiment).

        Never raises and never alters what the sync does: any failure is
        logged and swallowed. Writes the listing_* columns ONLY when the
        fingerprint differs from the stored one. A case with no stored
        fingerprint is baselined silently (that is not a "change"). Runs once
        per listing row but is idempotent per ROL: the first call stores the
        set's fingerprint and the following ones see it equal.
        """
        rows = (listing_rows_by_rol or {}).get(normalized_rol)
        if not rows:
            return
        try:
            new_fp = compute_listing_set_fingerprint(rows)
            old_fp = case.listing_fingerprint
            if new_fp == old_fp:
                return
            canonical = canonical_listing_rows(rows)
            old_rows = parse_listing_rows(case.listing_rows_raw)
            old_estado, old_cuaderno = case.listing_estado_raw, case.listing_cuaderno_raw
            if len(canonical) == 1:
                # Exactly what PR #339 stored for a one-row ROL.
                estado, cuaderno = rows[0].estado_cuaderno, rows[0].cuaderno
            else:
                values = per_field_values(canonical)
                estado, cuaderno = values["estado_cuaderno"], values["cuaderno"]
            case.listing_fingerprint = new_fp
            case.listing_fingerprint_at = datetime.utcnow()
            case.listing_estado_raw = truncate_raw(estado)
            case.listing_cuaderno_raw = truncate_raw(cuaderno)
            case.listing_rows_raw = serialize_listing_rows(rows)
            if old_fp is not None:
                logger.info(
                    "listing fingerprint changed case_id=%s rol=%s %s",
                    case.id, normalized_rol,
                    format_listing_change(old_rows, canonical, old_estado, old_cuaderno),
                )
        except Exception:
            logger.warning(
                "listing fingerprint failed for rol=%s; sync continues",
                normalized_rol, exc_info=True,
            )

    def _upsert_movement(
        self,
        case_id: int,
        scraped: ScrapedMovement,
        existing_by_key: Optional[dict] = None,
        es_historial: bool = False,
    ) -> Tuple[Optional[Movement], bool]:
        """
        Insert movement if it doesn't exist.

        ``es_historial`` is stored on an INSERTED row only (S8.1, decided by
        ``sync_movements``); an existing or healed row keeps its flag.

        When ``existing_by_key`` (a {(folio, description): Movement} map prefetched
        by the caller) is provided, the existence check is an in-memory lookup
        instead of a per-movement SELECT — see sync_movements' batch prefetch.

        A movement whose date does not parse, or whose description is only a
        date (a shifted-column scrape), is skipped with a WARNING instead of
        being stored with ``movement_date = now``.

        Returns:
            Tuple of (movement, is_new); ``(None, False)`` when skipped.
        """
        movement_date = self._parse_date(scraped.fecha)
        if movement_date is None or _DATE_ONLY.match(scraped.descripcion or ""):
            logger.warning(
                "skipping corrupted movement case_id=%s folio=%s fecha=%r "
                "descripcion=%r",
                case_id, scraped.folio, scraped.fecha, scraped.descripcion,
            )
            return None, False
        key = (scraped.folio, scraped.descripcion)

        # Check if movement already exists (by folio + description)
        if existing_by_key is not None:
            existing = existing_by_key.get(key)
        else:
            existing = self.db.query(Movement).filter(
                and_(
                    Movement.case_id == case_id,
                    Movement.folio == scraped.folio,
                    Movement.description == scraped.descripcion,
                )
            ).first()

        if existing:
            return existing, False

        repaired = self._find_repaired_movement(case_id, scraped, existing_by_key)
        if repaired is not None:
            return self._heal_movement(repaired, scraped, existing_by_key), False

        # Create new movement
        created_at = datetime.utcnow()
        movement = Movement(
            case_id=case_id,
            folio=scraped.folio,
            stage=scraped.etapa,
            procedure=scraped.tipo_tramite,
            description=scraped.descripcion,
            movement_date=movement_date,
            created_at=created_at,
            resumen=self._resumen_inicial(scraped, created_at),
            # S8.4: first seen now but dated over HISTORIAL_DIAS before detection is history too.
            es_historial=es_historial or movement_date < created_at - timedelta(days=HISTORIAL_DIAS),
        )
        self.db.add(movement)
        self.db.flush()
        # Keep the prefetched map consistent so a duplicate (folio, description)
        # later in the same batch resolves to the just-inserted row.
        if existing_by_key is not None:
            existing_by_key[key] = movement
        return movement, True
    
    def _resumen_inicial(self, scraped: ScrapedMovement, created_at: datetime) -> Optional[str]:
        """S7.5: prefix-only Sysgal summary of a movement being inserted, or None.

        Only after the ``sysgal_feed_desde`` activation. The setting comes from a
        short process cache and the summary is built in memory, so the insert
        costs no extra round-trip. The document text arrives later (downloader).
        """
        from app.services import app_settings
        from app.services.resumen_movimiento import corresponde_resumen, resumir

        if not corresponde_resumen(created_at, app_settings.sysgal_feed_desde(self.db)):
            return None
        return resumir(
            scraped.tipo_tramite, scraped.descripcion, scraped.folio, scraped.etapa, None
        )

    def _find_repaired_movement(
        self,
        case_id: int,
        scraped: ScrapedMovement,
        existing_by_key: Optional[dict],
    ) -> Optional[Movement]:
        """Return the single hand-repaired row this scrape corresponds to.

        A repaired row has the date text as its description and that text
        equals its own ``movement_date``. It matches when it has the scraped
        folio and the scraped date. Zero or several candidates -> None.
        """
        date_text = self._parse_date(scraped.fecha).strftime("%d/%m/%Y")
        if existing_by_key is not None:
            candidates = [
                m for (folio, _), m in existing_by_key.items()
                if folio == scraped.folio
            ]
        else:
            candidates = self.db.query(Movement).filter(
                and_(Movement.case_id == case_id, Movement.folio == scraped.folio)
            ).all()
        matches = [
            m for m in candidates
            if m.description == date_text
            and m.movement_date.strftime("%d/%m/%Y") == date_text
        ]
        return matches[0] if len(matches) == 1 else None

    def _heal_movement(
        self,
        movement: Movement,
        scraped: ScrapedMovement,
        existing_by_key: Optional[dict],
    ) -> Movement:
        """Restore the real text on a repaired row, keeping its id and links."""
        old_key = (movement.folio, movement.description)
        movement.description = scraped.descripcion
        movement.stage = scraped.etapa
        movement.procedure = scraped.tipo_tramite
        self.db.flush()
        if existing_by_key is not None:
            existing_by_key.pop(old_key, None)
            existing_by_key[(movement.folio, movement.description)] = movement
        logger.info(
            "healed repaired movement case_id=%s folio=%s description=%r",
            movement.case_id, movement.folio, movement.description,
        )
        return movement

    def _create_movement_alert(
        self, case: Case, movement: Movement, lawyer_id: int
    ) -> Optional[Alert]:
        """Create an alert for a new movement, addressed to one recipient.

        Approach C (ADR-005): the caller (``sync_movements``) fans out to
        every resolved recipient, so this creates exactly ONE Alert for
        ``lawyer_id`` — never assumes ``case.lawyer_id`` is the recipient.
        """
        alert = Alert(
            lawyer_id=lawyer_id,
            case_id=case.id,
            movement_id=movement.id,
            type="new_movement",
            title=f"Nuevo movimiento en {case.rol}",
            message=f"{movement.procedure}: {movement.description}",
            created_at=datetime.utcnow(),
        )
        self.db.add(alert)
        return alert
    
    def _get_or_create_court(self, tribunal_name: str, competencia: str) -> Court:
        """Get or create a court by name.

        N+1 fix: courts repeat heavily across a lawyer's caseload, so this
        checks an in-memory cache (self._court_cache) before hitting the DB.
        Both DB-fetched and newly-created courts are cached, so the 2nd+
        case sharing a tribunal is a cache hit, not another query.
        """
        # Normalize name
        name = tribunal_name.strip()

        cached = self._court_cache.get(name)
        if cached is not None:
            return cached

        existing = self.db.query(Court).filter(Court.name == name).first()
        if existing:
            self._court_cache[name] = existing
            return existing

        # Create new court
        # Generate code from name (e.g., "24º Juzgado Civil de Santiago" -> "24JCS")
        code = self._generate_court_code(name)

        court = Court(
            code=code,
            name=name,
            region=self._extract_region(name),
            type=competencia,
        )
        self.db.add(court)
        self.db.flush()
        self._court_cache[name] = court
        return court
    
    def _parse_caratulado(self, caratulado: str) -> Tuple[str, str]:
        """
        Parse caratulado into plaintiff and defendant.
        
        Example: "BANCO ITAU/FERNÁNDEZ" -> ("BANCO ITAU", "FERNÁNDEZ")
        """
        if "/" in caratulado:
            parts = caratulado.split("/", 1)
            return parts[0].strip(), parts[1].strip()
        return caratulado, ""
    
    def _parse_date(self, date_str: str) -> Optional[datetime]:
        """Parse date string from PJUD format (DD/MM/YYYY)."""
        if not date_str:
            return None
        
        try:
            return datetime.strptime(date_str, "%d/%m/%Y")
        except ValueError:
            try:
                return datetime.strptime(date_str, "%Y-%m-%d")
            except ValueError:
                return None
    
    def _map_status(self, estado_cuaderno: str) -> str:
        """Map PJUD estado to internal status."""
        estado_lower = estado_cuaderno.lower() if estado_cuaderno else ""
        
        if "archivado" in estado_lower or "terminado" in estado_lower:
            return "closed"
        elif "suspendido" in estado_lower:
            return "suspended"
        else:
            return "active"
    
    def _generate_court_code(self, name: str) -> str:
        """Generate a unique code for a court."""
        import re
        import hashlib
        
        # Try to extract number and type
        # "24º Juzgado Civil de Santiago" -> "24JCS"
        match = re.search(r"(\d+)", name)
        number = match.group(1) if match else ""
        
        # Get first letter of each significant word
        words = re.findall(r"[A-Z][a-z]+", name)
        initials = "".join(w[0] for w in words[:3])
        
        # Append a deterministic hash of the full name so that two distinct
        # courts sharing the same number+initials do NOT collide on the unique
        # `code` column (e.g. "1º Juzgado Civil de Santiago" and
        # "1º Juzgado Civil de San Miguel" both reduce to "1JCS").
        suffix = hashlib.md5(name.encode()).hexdigest()[:8].upper()
        code = f"{number}{initials}{suffix}"

        return code[:20]
    
    def _extract_region(self, court_name: str) -> str:
        """Extract region from court name."""
        # Common regions in court names
        regions = {
            "Santiago": "RM",
            "Valparaíso": "V",
            "Viña del Mar": "V",
            "Concepción": "VIII",
            "Temuco": "IX",
            "Puerto Montt": "X",
            "Antofagasta": "II",
            "La Serena": "IV",
            "Rancagua": "VI",
            "Talca": "VII",
            "Valdivia": "XIV",
            "Punta Arenas": "XII",
        }
        
        for city, region in regions.items():
            if city.lower() in court_name.lower():
                return region
        
        return "RM"  # Default to Santiago


def convert_api_cases_to_scraped(api_cases: list) -> List[ScrapedCase]:
    """
    Convert API response cases to ScrapedCase objects.
    
    Args:
        api_cases: List of dicts from API response
    
    Returns:
        List of ScrapedCase objects
    """
    return [
        ScrapedCase(
            rol=c.get("rol", ""),
            tribunal=c.get("tribunal", ""),
            caratulado=c.get("caratulado", ""),
            fecha_ingreso=c.get("fecha_ingreso", ""),
            estado_cuaderno=c.get("estado_cuaderno", ""),
            cuaderno=c.get("cuaderno", ""),
            institucion=c.get("institucion"),
        )
        for c in api_cases
    ]


def convert_api_movements_to_scraped(api_movements: list) -> List[ScrapedMovement]:
    """
    Convert API response movements to ScrapedMovement objects.
    
    Args:
        api_movements: List of dicts from API response
    
    Returns:
        List of ScrapedMovement objects
    """
    return [
        ScrapedMovement(
            folio=m.get("folio", ""),
            fecha=m.get("fecha", ""),
            tipo_tramite=m.get("tipo_tramite", ""),
            descripcion=m.get("descripcion", ""),
            etapa=m.get("etapa"),
            foja=m.get("foja"),
            tiene_documento=m.get("tiene_documento", False),
        )
        for m in api_movements
    ]


async def fetch_case_details_parallel(
    case_ids: List[str],
    fetch_func: Callable[[str], Awaitable[T]],
    max_concurrent: int = MAX_CONCURRENT_FETCHES,
) -> List[Tuple[str, Optional[T], Optional[str]]]:
    """
    Fetch case details in parallel with limited concurrency.
    
    Args:
        case_ids: List of case ROLs to fetch
        fetch_func: Async function that takes a ROL and returns case details
        max_concurrent: Maximum concurrent fetches (default: 3)
    
    Returns:
        List of tuples: (rol, result, error_message)
        - result is None if fetch failed
        - error_message is None if fetch succeeded
    
    Example:
        async def fetch_detail(rol: str) -> dict:
            async with BrowserFactory() as factory:
                page = await factory.new_page(session)
                scraper = CivilScraper(page=page)
                return await scraper.get_case_detail(rol)
        
        results = await fetch_case_details_parallel(rols, fetch_detail)
        for rol, detail, error in results:
            if detail:
                process_detail(rol, detail)
            else:
                log_error(rol, error)
    """
    semaphore = asyncio.Semaphore(max_concurrent)
    
    async def fetch_with_semaphore(rol: str) -> Tuple[str, Optional[T], Optional[str]]:
        async with semaphore:
            try:
                logger.debug(f"Fetching case detail: {rol}")
                result = await fetch_func(rol)
                logger.debug(f"Fetched case detail: {rol}")
                return (rol, result, None)
            except Exception as e:
                logger.warning(f"Failed to fetch case {rol}: {e}")
                return (rol, None, str(e))
    
    logger.info(f"Fetching {len(case_ids)} case details (max {max_concurrent} concurrent)")
    tasks = [fetch_with_semaphore(rol) for rol in case_ids]
    results = await asyncio.gather(*tasks)
    
    successful = sum(1 for _, result, _ in results if result is not None)
    logger.info(f"Fetched {successful}/{len(case_ids)} case details successfully")

    return results


# Default cap on cases processed for movement detection in an on-demand sync
MOVEMENT_CHECK_DEFAULT_MAX = 5


def _select_cases_for_movement_check(
    api_cases: list,
    rol: Optional[str],
    max_cases: int = MOVEMENT_CHECK_DEFAULT_MAX,
) -> list:
    """
    Choose which scraped cases to run movement detection on.

    Args:
        api_cases: List of PJUDCase objects returned by get_my_cases.
        rol: If provided, return only the case whose .rol matches.
             If None, return at most *max_cases* from the front of the list.
        max_cases: Cap when no rol filter is given (default: 5).

    Returns:
        Filtered/capped list of PJUDCase objects.
    """
    if rol:
        # Normalize both sides (strip + upper) so format/whitespace
        # mismatches don't silently return [] and skip movement detection.
        normalized_rol = rol.strip().upper()
        return [c for c in api_cases if c.rol.strip().upper() == normalized_rol]
    return api_cases[:max_cases]


def case_belongs_to_lawyer(lawyer_id: int):
    """SQL clause: ``lawyer_id`` owns the case OR has a sighting of it.

    Transitional (T3b): once cases are owned by the firm lawyer,
    ``Case.lawyer_id == L`` no longer identifies L's caseload; the sighting in
    ``case_lawyer_source`` does. Uses an IN subquery (not a JOIN) so row counts
    never change.
    """
    return or_(
        Case.lawyer_id == lawyer_id,
        Case.id.in_(
            select(CaseLawyerSource.case_id).where(
                CaseLawyerSource.lawyer_id == lawyer_id
            )
        ),
    )


def _mark_detail_checked(db: Session, lawyer_id: int, db_case: Case) -> None:
    """Stamp ``last_detail_checked_at`` on ``db_case`` and its siblings.

    Siblings: same ROL, same court, same competencia, visible to the lawyer,
    other id. One UPDATE, timestamp only (the visit scraped that ROL once; it
    claims nothing about the siblings' own data beyond "checked"). Without it
    the sibling would stay at the front of the rotation forever.
    """
    now = datetime.utcnow()
    db_case.last_detail_checked_at = now
    # Sibling ids come from the candidates query of _pick_db_case_for_api_case
    # (no extra SELECT); a single-row ROL has none and costs no statement.
    sibling_ids = getattr(db_case, "_sibling_ids", None)
    if sibling_ids:
        db.query(Case).filter(Case.id.in_(sibling_ids)).update(
            {Case.last_detail_checked_at: now}, synchronize_session=False
        )


def _pick_db_case_for_api_case(
    db: Session, lawyer_id: int, normalized_rol: str, api_case: Any
) -> Optional[Case]:
    """The lawyer's Case row for ``api_case``, preferring its court and cuaderno.

    One lawyer can see the same ROL in several courts or cuadernos (separate
    rows since uq_cases_identity), so ROL alone can pick the wrong one. Still
    ONE query: the candidates come with their court name. Ranking: court match
    first, then cuaderno match, then lowest id. Never another court's case: when
    the api case carries a tribunal and no candidate is in it (even a single
    one), or it carries none and the candidates span several courts, it returns
    None and logs. Without a tribunal, cuadernos of ONE court rank as before.
    """
    from app.services.estado_diario_probe import normalize_court_name

    candidates = (
        db.query(Case, Court.name)
        .outerjoin(Court, Court.id == Case.court_id)
        .filter(case_belongs_to_lawyer(lawyer_id), Case.rol == normalized_rol)
        .order_by(Case.id)
        .all()
    )
    if not candidates:
        return None

    tribunal = getattr(api_case, "tribunal", None)
    cuaderno = getattr(api_case, "cuaderno", None)
    want_court = normalize_court_name(tribunal) if isinstance(tribunal, str) else ""
    want_proc = (cuaderno or "").strip().upper() if isinstance(cuaderno, str) else ""

    def rank(candidate: Tuple[Case, Optional[str]]) -> Tuple[int, int]:
        case, court_name = candidate
        court_hit = bool(want_court) and normalize_court_name(court_name) == want_court
        proc_hit = bool(want_proc) and (case.procedure or "").strip().upper() == want_proc
        return (0 if court_hit else 1, 0 if proc_hit else 1)

    court_hit = any(rank(c)[0] == 0 for c in candidates)
    several_courts = len({c.court_id for c, _ in candidates}) > 1
    if not court_hit and (want_court or several_courts):
        logger.warning(
            "_pick_db_case_for_api_case: rol=%s lawyer=%s has %d case(s) and none is "
            "in tribunal %r; skipping (never another court's case)",
            normalized_rol, lawyer_id, len(candidates), tribunal,
        )
        return None

    # min() is stable: ties keep the lowest id (candidates are ordered by id).
    chosen = min(candidates, key=rank)[0]
    # Siblings = same ROL AND court AND competencia (same causa, other
    # cuaderno): _mark_detail_checked stamps them with the chosen row.
    chosen._sibling_ids = [
        c.id
        for c, _ in candidates
        if c.id != chosen.id
        and c.court_id == chosen.court_id
        and c.competencia == chosen.competencia
    ]
    return chosen


def _select_cases_for_detail_rotation(
    db: Session,
    lawyer_id: int,
    competencia: str,
    api_cases: list,
    batch_size: int,
    reserved_first: bool = False,
    priority_rols: Optional[Iterable[str]] = None,
    priority_since: Optional[datetime] = None,
) -> list:
    """Select PJUDCase objects for detail scraping via DB-driven rotation.

    Queries Case rows for this lawyer + competencia ordered by
    ``last_detail_checked_at ASC NULLS FIRST, filed_at DESC`` with a LIMIT of
    *batch_size*.  Each DB row is matched to *api_cases* by normalized ROL so
    the returned objects carry the live ``case_token`` required for scraping.

    Args:
        db: Active SQLAlchemy session.
        lawyer_id: Filter to this lawyer's cases.
        competencia: Filter to this competencia (e.g. "civil").
        api_cases: Live PJUD case list from ``get_my_cases``.
        batch_size: Maximum number of cases to return.

    Podada cases (``Case.poda_at`` not null — see ``app.services.poda``) are
    excluded: a podada causa has no commercial coverage left, so scraping it
    would burn budget on causas the poda explicitly decided to stop watching.

    Returns:
        List of PJUDCase objects (subset of *api_cases*) in rotation order,
        skipping DB cases absent from *api_cases* or without a ``case_token``.
        If no Case rows exist in DB for this lawyer+competencia, returns
        ``api_cases[:batch_size]`` so the caller is never starved. If DB rows
        exist but EVERY one is podada, returns ``[]`` instead of falling
        back — see the comment at the empty-result branch below for why.
    """
    # Year scope: only detail-scrape cases whose ROL year (the YYYY in "C-N-YYYY")
    # is >= settings.DETAIL_MIN_YEAR. 0 disables the filter. Unparseable ROLs are
    # NOT excluded (fail-open) so a format quirk never silently drops a case.
    min_year = settings.DETAIL_MIN_YEAR

    def _year_ok(rol: str) -> bool:
        if min_year <= 0:
            return True
        try:
            last = rol.rsplit("-", 1)[-1]
        except (AttributeError, IndexError):
            return True
        # Only enforce the filter when the suffix is a real 4-digit year (YYYY).
        # Non-standard ROLs fail open so a format quirk never silently drops a case.
        if len(last) != 4 or not last.isdigit():
            return True
        return int(last) >= min_year

    # Build lookup: normalized_rol → api_case (live token + within the year scope).
    # A ROL can list several rows (cuadernos, or one per court), so the value
    # is the list of live api_cases of that ROL, in listing order.
    api_lookup: dict = {}
    for ac in api_cases:
        if ac.case_token and _year_ok(ac.rol):
            api_lookup.setdefault(ac.rol.strip().upper(), []).append(ac)

    # Year-scoped fallback used when DB rotation can't be applied.
    fallback = [ac for ac in api_cases if ac.case_token and _year_ok(ac.rol)][:batch_size]

    # Rotation order; the year filter + batch cap are applied in Python below
    # (parsing the ROL year in SQL is not portable across Postgres/SQLite).
    order_clauses = []
    if reserved_first:
        order_clauses.append(Case.consulta_reserved.desc())

    # A LIVE deadline (active, not yet due) is the one thing that cancels every
    # demotion below. Built once and referenced by both clauses so the
    # selection stays a single statement.
    plazos_vivos = (
        select(func.count(CaseDeadline.id))
        .where(
            CaseDeadline.case_id == Case.id,
            CaseDeadline.status == "active",
            CaseDeadline.due_date >= _today_chile(),
        )
        .correlate(Case)
        .scalar_subquery()
    )

    # Secondary-cuaderno demotion. PJUD splits one judicial case into cuadernos:
    # the main one ("Principal") plus secondary ones (medidas prejudiciales,
    # incidentes, apremios). We keep ONE Case row per cuaderno, so without this
    # the rotation spends most of its budget re-reading cuadernos instead of
    # real cases -- measured 2026-10-20 on QA, 60% of the 1.082 daily detail
    # reads, with one lawyer burning 131 of its 156 daily reads on 199 medidas
    # prejudiciales re-read every 1,5 days.
    #
    # WHICH FIELD: Case.procedure, written as ``procedure = scraped.cuaderno``
    # by sync/ingest. It is the per-row cuaderno and is never NULL in
    # production (measured: 0 of 15.201 rows). Case.listing_cuaderno_raw is NOT
    # usable here: it stores the whole listing cell, which CONCATENATES every
    # cuaderno of that listing row ("Incidente Nulidad de lo Obrado |
    # Principal"), and it is NULL for the 4.064 rows never detail-scraped.
    #
    # The rule SINKS a row, it never removes it. An inert secondary cuaderno
    # read less than N days ago sorts below everything else; past N days it
    # rejoins the rotation at its true age, and when there is nothing else to
    # scrape it still fills the batch. Never sunk:
    #   - the Principal cuaderno;
    #   - a row whose cuaderno we cannot identify (NULL/blank): unknown means
    #     "treat as a real case", because being wrong that way is safe and
    #     being wrong the other way blinds the firm;
    #   - any row carrying a LIVE deadline (active, not yet due). 13 of the 54
    #     live deadlines measured that day lived on a secondary cuaderno, so
    #     dropping those rows would blind a quarter of the live fatal plazos.
    # Sits BELOW the fatal-plazo / pending-docs / reserved slots (inserted at
    # the head below) and ABOVE the age rotation, so no priority slot loses.
    if (
        settings.DETAIL_SECONDARY_CUADERNO_DEMOTE
        and settings.DETAIL_SECONDARY_CUADERNO_MIN_DAYS > 0
    ):
        cuaderno = func.lower(func.trim(func.coalesce(Case.procedure, "")))
        leido_hace_poco = datetime.utcnow() - timedelta(
            days=settings.DETAIL_SECONDARY_CUADERNO_MIN_DAYS
        )
        cuaderno_secundario_inerte = and_(
            cuaderno != "",
            cuaderno.notlike("principal%"),
            plazos_vivos == 0,
            Case.last_detail_checked_at.isnot(None),
            Case.last_detail_checked_at > leido_hace_poco,
        )
        # False sorts before True, so the sunk rows go last.
        order_clauses.append(cuaderno_secundario_inerte.asc())

    # Dormancy demotion. A causa that has not produced a single movement in
    # over DETAIL_DORMANT_DAYS days is re-read by the rotation at exactly the
    # same frequency as one notified yesterday. Measured 2026-10-21 on the live
    # QA DB, over the 15.201 rows in rotation: 2.976 had not moved in over a
    # year (1.245 over two, 367 over three), and NONE of them carried a live
    # deadline that day.
    #
    # WHY THIS IS SAFE: the rotation is not the firm's only eye. The OJV
    # estado-diario feed reads PJUD's daily docket per lawyer and jumps the
    # causas it names to the front of the queue (``priority_rols`` below,
    # gated by DETAIL_FEED_PRIORITY_ENABLED, ON in the station). A dormant
    # causa that WAKES UP is caught there. The rotation exists for what nobody
    # told us about, and that is what gets the freed capacity.
    #
    # The rule SINKS a row, it never removes it. Past
    # DETAIL_DORMANT_MIN_DAYS the row rejoins the rotation at its true age --
    # and since the age order is "least recently read first", a dormant row
    # that has waited that long is OLDER than the hot frontier and therefore
    # wins its slot. So DETAIL_DORMANT_MIN_DAYS is the worst case a dormant
    # causa can go unseen by the rotation, not a floor it drifts past. A
    # cartera made only of dormant rows still fills its batch.
    #
    # Never sunk:
    #   - a causa that moved inside the window;
    #   - a causa with NO ``last_movement_at`` (3.699 rows, 1.758 of them never
    #     detail-scraped at all). The absence of a movement on record is not
    #     evidence of dormancy, it is the absence of evidence: being wrong
    #     towards "real case" costs capacity, being wrong the other way blinds
    #     the firm. Same rule the cuaderno clause applies to an unknown
    #     cuaderno;
    #   - any row carrying a LIVE deadline (active, not yet due), deliberately
    #     broader than just the fatal types.
    #
    # COMPOSITION WITH THE CUADERNO CLAUSE: both are ORDER BY terms of this
    # same statement, cuaderno first, so the sort key is
    # ``(cuaderno inerte, durmiente, edad)`` and the buckets are
    # real+viva < real+durmiente < cuaderno+viva < cuaderno+durmiente. A row
    # that is BOTH lands last -- correctly, it is the least deserving row in
    # the cartera. The windows do NOT add up: both predicates test the same
    # ``last_detail_checked_at`` against their own window, so a both-row's
    # effective minimum interval is max(14, 90) = 90 days, never 104.
    #
    # Sits BELOW the fatal-plazo / pending-docs / reserved slots (inserted at
    # the head below) and ABOVE the age rotation, so no priority slot loses.
    if (
        settings.DETAIL_DORMANT_DEMOTE
        and settings.DETAIL_DORMANT_DAYS > 0
        and settings.DETAIL_DORMANT_MIN_DAYS > 0
    ):
        quieta_desde = datetime.utcnow() - timedelta(
            days=settings.DETAIL_DORMANT_DAYS
        )
        releida_hace_poco = datetime.utcnow() - timedelta(
            days=settings.DETAIL_DORMANT_MIN_DAYS
        )
        causa_durmiente = and_(
            Case.last_movement_at.isnot(None),
            Case.last_movement_at < quieta_desde,
            plazos_vivos == 0,
            Case.last_detail_checked_at.isnot(None),
            Case.last_detail_checked_at > releida_hace_poco,
        )
        # False sorts before True, so the sunk rows go last.
        order_clauses.append(causa_durmiente.asc())

    # NULLS FIRST only matters for scope "all" (never-detailed go first). Under
    # "fresh" there are no NULLs in the set, so this reads as "least recently
    # checked first"; under "backlog" every row is NULL, so filed_at DESC decides.
    order_clauses.extend([
        Case.last_detail_checked_at.asc().nullsfirst(),
        Case.filed_at.desc(),
    ])
    # PDF backfill: when enabled, prioritize cases with the most pending
    # documents so re-scraping (which re-captures fresh PJUD tokens and
    # downloads PDFs inline) drains the pending-PDF backlog fastest. This is
    # the dominant backfill signal, so it goes FIRST — ahead of reserved/
    # last_detail/filed. A correlated scalar subquery keeps it portable across
    # Postgres and SQLite (no LEFT JOIN + GROUP BY needed).
    # Causas prioritarias (S5): a causa some lawyer marked (EXISTS a
    # case_priority row) that was never read or not read in the last
    # DETAIL_PRIORITY_MIN_HOURS goes to the front of the rotation. Inserted at
    # the head HERE, before the fatal-plazo / pending-docs / requested-docs
    # blocks below insert theirs at index 0, so the final order is: requested
    # docs > pending docs > fatal plazo > pending priority > cuaderno /
    # dormancy demotions > age. Correlated EXISTS: same single statement, no
    # N+1. The same expression is also selected as a column so the Python loop
    # knows which rows are hits without another query.
    priority_pending = None
    if settings.DETAIL_PRIORITY_ENABLED:
        priority_cutoff = datetime.utcnow() - timedelta(
            hours=settings.DETAIL_PRIORITY_MIN_HOURS
        )
        priority_pending = sa_case(
            (
                and_(
                    select(CasePriority.id)
                    .where(CasePriority.case_id == Case.id)
                    .correlate(Case)
                    .exists(),
                    or_(
                        Case.last_detail_checked_at.is_(None),
                        Case.last_detail_checked_at < priority_cutoff,
                    ),
                ),
                1,
            ),
            else_=0,
        )
        order_clauses.insert(0, priority_pending.desc())

    # HIGHEST priority: a FATAL plazo about to expire. Re-reading the case
    # before the window closes is the only way to notice the firm already
    # acted -- otherwise we keep telling a lawyer to do what he did (real
    # incident 2026-10-20, C-4124-2026) and we also miss a genuine lapse.
    # Already-expired plazos are excluded on purpose: re-reading changes
    # nothing for them and they would starve the live ones.
    if settings.DETAIL_FATAL_PLAZO_DAYS > 0:
        hoy = _today_chile()
        plazo_fatal_inminente = (
            select(func.count(CaseDeadline.id))
            .where(
                CaseDeadline.case_id == Case.id,
                CaseDeadline.status == "active",
                CaseDeadline.deadline_type.in_(tuple(FATAL_DEADLINE_VALUES)),
                CaseDeadline.due_date >= hoy,
                CaseDeadline.due_date
                <= hoy + timedelta(days=settings.DETAIL_FATAL_PLAZO_DAYS),
            )
            .correlate(Case)
            .scalar_subquery()
        )
        order_clauses.insert(0, plazo_fatal_inminente.desc())

    if settings.DETAIL_PENDING_DOCS_FIRST:
        pending_docs = (
            select(func.count(Document.id))
            .where(Document.case_id == Case.id, Document.status == "pending")
            .correlate(Case)
            .scalar_subquery()
        )
        order_clauses.insert(0, pending_docs.desc())

    # A document a user asked to open (prioridad_solicitada_at) and that is
    # still pending/failed puts its case at the very front, oldest request
    # first. Correlated scalar subquery: one statement, no N+1.
    oldest_priority_request = (
        select(func.min(Document.prioridad_solicitada_at))
        .where(
            Document.case_id == Case.id,
            Document.prioridad_solicitada_at.isnot(None),
            Document.status.in_(("pending", "failed")),
        )
        .correlate(Case)
        .scalar_subquery()
    )
    order_clauses[0:0] = [
        oldest_priority_request.is_(None).asc(),
        oldest_priority_request.asc(),
    ]

    base_filter = (case_belongs_to_lawyer(lawyer_id), Case.competencia == competencia)

    # Freshness/backlog cut (DETAIL_ROTATION_SCOPE). It is ADDED to the filters
    # above; "all" adds nothing.
    scope = settings.DETAIL_ROTATION_SCOPE
    if scope == "fresh":
        scope_filter = (Case.last_detail_checked_at.isnot(None),)
        outside_filter = (Case.last_detail_checked_at.is_(None),)
    elif scope == "backlog":
        scope_filter = (Case.last_detail_checked_at.is_(None),)
        outside_filter = (Case.last_detail_checked_at.isnot(None),)
    else:
        scope_filter = outside_filter = ()

    def _log_scope(selected: int) -> None:
        if scope == "all":
            return
        # Causas on the other side of the cut that passed every other filter
        # (not podada, year in scope). One extra query per selection, not per case.
        outside_rols = (
            db.query(Case.rol)
            .filter(*base_filter, Case.poda_at.is_(None), *outside_filter)
            .all()
        )
        left_outside = sum(1 for (rol,) in outside_rols if _year_ok(rol))
        logger.info(
            "Detail rotation scope: scope=%s lawyer_id=%s competencia=%s selected=%d "
            "left_outside_cut=%d (other side of the cut, waiting for the other station)",
            scope, lawyer_id, competencia, selected, left_outside,
        )

    # podadas no consumen presupuesto de scraping
    rotation_query = (
        db.query(Case, priority_pending.label("priority_pending"))
        if priority_pending is not None
        else db.query(Case)
    )
    rotation_rows = (
        rotation_query
        .filter(*base_filter, Case.poda_at.is_(None), *scope_filter)
        .order_by(*order_clauses)
        .all()
    )
    if priority_pending is not None:
        db_cases = [row[0] for row in rotation_rows]
        priority_ids = {row[0].id for row in rotation_rows if row[1]}
    else:
        db_cases = rotation_rows
        priority_ids = set()

    if not db_cases:
        # Distinguish "no Case rows at all for this lawyer+competencia" (DB
        # truly empty for this scope — legitimate to fall back to live cases so
        # the worker is never starved) from "every row is podada" (poda
        # explicitly decided these causas are not worth scraping; falling back
        # there would re-scrape them and make poda pointless). The existence
        # check only runs on this cold branch, never on the hot rotation path.
        has_any_case = db.query(Case.id).filter(*base_filter).first() is not None
        if has_any_case:
            # Every DB case for this lawyer+competencia is podada — nothing to
            # scrape ON PURPOSE. Do NOT fall back to live api_cases here, or
            # poda would be undone every single rotation cycle.
            _log_scope(0)
            return []
        # Empty DB for this lawyer+competencia — fall back to live cases. Those
        # are by definition never-detailed, so only "all"/"backlog" may adopt
        # them; "fresh" must not.
        if scope == "fresh":
            _log_scope(0)
            return []
        _log_scope(len(fallback))
        return fallback

    # Delta-sync: causas notified by the OJV estado-diario feed take up to
    # ``feed_slots`` places of the batch (the CAP); the age rotation keeps the
    # rest (the FLOOR, ``batch_size - feed_slots``). Unused feed slots go back
    # to the rotation. Feed hits beyond the cap wait for a later cycle: they do
    # NOT leak into the rotation slots, or 190 notified causas (measured
    # 2026-10-15, lawyer 17) would still starve the forgotten queue.
    feed_keys: set = set()
    feed_slots = 0
    if settings.DETAIL_FEED_PRIORITY_ENABLED and priority_rols:
        feed_keys = {r.strip().upper() for r in priority_rols if r and r.strip()}
        # The cap is a SHARE of the batch, not an absolute number.
        #
        # It was written against DETAIL_BATCH_SIZE, the batch the scheduler
        # passes. Other callers pass their own, and three of them are SMALLER
        # than the cap: scripts/freshness_sync.py has CONSULTA_BATCH = 15 and
        # CU_ROTATOR_BATCH = 15 against a cap of 20. With an absolute cap those
        # runs hand the feed EVERY slot they have and leave the age rotation a
        # floor of ZERO -- exactly the starvation the cap exists to prevent
        # (see the measurement in the comment above: 190 notified causas,
        # lawyer 17, 2026-10-15).
        #
        # Scaling it keeps the scheduler's own batch on the same number it has
        # always had, since there batch_size == DETAIL_BATCH_SIZE.
        base_lote = max(settings.DETAIL_BATCH_SIZE, 1)
        tope = max(settings.DETAIL_FEED_MAX_PER_BATCH, 0)
        if batch_size != base_lote:
            tope = int(round(tope * batch_size / base_lote))
        feed_slots = min(tope, batch_size)

    # Causas prioritarias (S5) take up to ``priority_slots`` places, scaled by
    # batch_size / DETAIL_BATCH_SIZE exactly like the feed cap. Unused slots go
    # back to the rotation; hits beyond the cap wait for a later cycle (they do
    # NOT leak into rotation slots).
    #
    # COMPOSITION WITH THE FEED CAP: the feed fills first (feed_slots), then the
    # priority hits (priority_slots), and the age rotation keeps the rest, i.e.
    # a floor of ``max(batch_size - feed_slots - priority_slots, 0)``. Both
    # caps are enforced on their own hits, so when feed + priority together
    # exceed the batch the final trim to batch_size cuts the tail (rotation
    # first) and neither cap is ever exceeded. A causa that is BOTH a feed hit
    # and a priority hit is counted as a feed hit.
    priority_slots = 0
    if priority_ids:
        base_lote_p = max(settings.DETAIL_BATCH_SIZE, 1)
        tope_p = max(settings.DETAIL_PRIORITY_MAX_PER_BATCH, 0)
        if batch_size != base_lote_p:
            tope_p = int(round(tope_p * batch_size / base_lote_p))
        priority_slots = min(tope_p, batch_size)
    priority_picked_n = 0
    priority_waiting = 0

    def _is_pending_feed_hit(db_case) -> bool:
        if db_case.rol.strip().upper() not in feed_keys:
            return False
        # Already visited since the feed's date: it is an ordinary causa again,
        # otherwise the same hits would hold the feed slots all day.
        checked = db_case.last_detail_checked_at
        return priority_since is None or checked is None or checked < priority_since

    # Rows sharing (ROL, court) are siblings of one causa (Principal + Medida
    # prejudicial...): one visit covers them all (detect_and_sync_movements
    # stamps the siblings), so the batch never books the causa twice. The same
    # ROL in ANOTHER court is a different causa and is picked on its own, with
    # the api_case whose tribunal matches its court (one query for the names).
    from app.services.estado_diario_probe import normalize_court_name

    court_names: dict = {}
    court_ids = {c.court_id for c in db_cases if c.court_id is not None}
    if court_ids:
        court_names = dict(
            db.query(Court.id, Court.name).filter(Court.id.in_(court_ids)).all()
        )
    picked_causas: set = set()
    used_api_ids: set = set()
    courts_by_rol: dict = {}
    for c in db_cases:
        courts_by_rol.setdefault(c.rol.strip().upper(), set()).add(c.court_id)

    def _api_case_for(db_case):
        candidates = api_lookup.get(db_case.rol.strip().upper(), [])
        want = normalize_court_name(court_names.get(db_case.court_id))
        free = [ac for ac in candidates if id(ac) not in used_api_ids]
        for ac in free:
            tribunal = getattr(ac, "tribunal", None)
            if want and isinstance(tribunal, str) and normalize_court_name(tribunal) == want:
                return ac
        # No tribunal match. Only when the lawyer's rows for this ROL span ONE
        # court is there nothing to confuse, so the first unused listing row is
        # safe (covers court names that normalize differently). With several
        # courts, borrowing would scrape one causa twice and leave the other
        # row unstamped at the front of the order: skip it this cycle.
        if len(courts_by_rol.get(db_case.rol.strip().upper(), ())) == 1 and free:
            return free[0]
        return None

    feed_picked: list = []
    feed_waiting = 0
    rotation_picked: list = []
    for db_case in db_cases:
        if not _year_ok(db_case.rol):
            continue
        causa = (db_case.rol.strip().upper(), db_case.court_id)
        if causa in picked_causas:
            continue
        api_case = _api_case_for(db_case)
        if api_case is None:
            continue
        if feed_keys and _is_pending_feed_hit(db_case):
            if len(feed_picked) < feed_slots:
                feed_picked.append(api_case)
                picked_causas.add(causa)
                used_api_ids.add(id(api_case))
            else:
                feed_waiting += 1
            continue
        if db_case.id in priority_ids:
            if priority_picked_n >= priority_slots:
                priority_waiting += 1
                continue
            priority_picked_n += 1
        rotation_picked.append(api_case)
        picked_causas.add(causa)
        used_api_ids.add(id(api_case))
        if len(rotation_picked) >= batch_size and (
            not feed_keys or len(feed_picked) >= feed_slots
        ):
            break
    result = (feed_picked + rotation_picked)[:batch_size]
    if feed_keys:
        logger.info(
            "Detail rotation feed priority: lawyer_id=%s competencia=%s feed_rows=%d "
            "feed_selected=%d feed_over_cap=%d rotation_selected=%d cap=%d",
            lawyer_id, competencia, len(feed_keys), len(feed_picked), feed_waiting,
            len(result) - len(feed_picked), feed_slots,
        )

    if priority_ids:
        logger.info(
            "Detail rotation causas prioritarias: lawyer_id=%s competencia=%s "
            "pending=%d selected=%d over_cap=%d cap=%d",
            lawyer_id, competencia, len(priority_ids), priority_picked_n,
            priority_waiting, priority_slots,
        )

    # Ghost-case guard: DB had rows but none matched live api_cases (stale/archived
    # cases removed from PJUD).  Those rows have NULL last_detail_checked_at so they
    # sit permanently at the front of the rotation order and starve live cases.
    # Fall back to live api_cases so rotation is not blocked by ghost rows.
    if not result and db_cases:
        if scope != "all":
            # The live list is NOT scope-aware (it carries no detail timestamps):
            # falling back would hand out causas from the other side of the cut.
            _log_scope(0)
            return []
        return fallback

    _log_scope(len(result))
    return result


def _oldest_unchecked_label(db: Session, lawyer_id: int) -> str:
    """Return a human-readable rotation status label.

    SQL MIN() ignores NULLs, so never-checked cases (NULL last_detail_checked_at)
    are counted explicitly and reported separately from the oldest checked timestamp.
    """
    never_checked = (
        db.query(func.count(Case.id))
        .filter(case_belongs_to_lawyer(lawyer_id), Case.last_detail_checked_at.is_(None))
        .scalar()
        or 0
    )
    oldest_checked = (
        db.query(func.min(Case.last_detail_checked_at))
        .filter(case_belongs_to_lawyer(lawyer_id), Case.last_detail_checked_at.isnot(None))
        .scalar()
    )
    if oldest_checked is None:
        return f"{never_checked} never-checked; oldest-checked: none"
    age = datetime.utcnow() - oldest_checked
    return (
        f"{never_checked} never-checked; "
        f"oldest-checked: {age.days}d {age.seconds // 3600}h ago"
    )


def emit_deadline_alerts(
    db: Session,
    case: Case,
    transition: SemaforoTransition,
    *,
    budget: Optional[NotifyBudget] = None,
) -> int:
    """Fan out ROJO-entry / fatal-deadline alerts for one recompute transition.

    The highest-value gap this closes: ``DeadlineEngine.recompute_case``
    computes the semáforo but never told anyone when a case turned critical.
    This is the small alert-fan-out helper the engine deliberately does NOT
    own (``DeadlineEngine`` stays free of any notification imports) — callers
    (``_maybe_recompute_deadlines``) call this right after recomputing.

    Transition-based = naturally de-duped: an already-ROJO case that
    recomputes and stays ROJO does not re-alert (see
    ``SemaforoTransition.entered_rojo`` / ``.fatal_appeared``). A case
    leaving ROJO never alerts either — only entering it does.

    Mirrors ``sync_movements``'s recipient-resolution + NotifyBudget-gated
    dispatch (ADR-005): one Alert + one notification dispatch per recipient
    resolved via ``resolve_case_alert_recipients``, falling back to the
    case's existing owner lawyer when no internal recipient resolves yet.
    Alerts are ALWAYS persisted; only the email/webhook DISPATCH is
    budget-gated. Never raises — the caller wraps this in a best-effort
    try/except so a notification failure never breaks ingest/sync.

    Returns the number of Alert rows created (0 when there is no qualifying
    transition, or no resolvable recipient).
    """
    if not (transition.entered_rojo or transition.fatal_appeared):
        return 0

    tribunal = case.court.name if case.court else "tribunal no especificado"
    plazo_txt = _plazo_texto(case.next_deadline_at)

    events: list[tuple[str, str, str]] = []
    if transition.entered_rojo:
        events.append((
            "semaforo_rojo",
            f"⚠️ Causa {case.rol} pasó a ROJO",
            f"La causa {case.rol} ante {tribunal} pasó a estado ROJO. {plazo_txt}",
        ))
    if transition.fatal_appeared:
        events.append((
            "deadline_fatal",
            f"⏰ Plazo fatal en causa {case.rol}",
            f"La causa {case.rol} ante {tribunal} tiene un plazo fatal próximo. {plazo_txt}",
        ))

    return _fan_out_case_alerts(db, case, events, budget=budget)


def _fan_out_case_alerts(
    db: Session,
    case: Case,
    events: list,
    *,
    budget: Optional[NotifyBudget] = None,
) -> int:
    """Persist one Alert per (event, recipient) and dispatch it (budget-gated).

    ``events`` holds ``(alert_type, title, message)`` or
    ``(alert_type, title, message, movement_id)`` tuples. Recipients come from
    ``resolve_case_alert_recipients`` with the case owner as fallback. Alerts are
    ALWAYS persisted; only the email/webhook DISPATCH is budget-gated.
    Returns the number of Alert rows created.
    """
    from app.services.lawyer_roster import resolve_case_alert_recipients

    recipients = resolve_case_alert_recipients(db, case)
    if not recipients:
        # Business-purpose fallback — follows the asignación-por-nivel override.
        fallback_lawyer = (
            db.query(Lawyer).filter(Lawyer.id == case.effective_lawyer_id).first()
        )
        recipients = [fallback_lawyer] if fallback_lawyer else []
    if not recipients:
        return 0

    recipient_webhooks: dict = {}
    for recipient in recipients:
        recipient_webhooks[recipient.id] = db.query(Webhook).filter(
            Webhook.lawyer_id == recipient.id,
            Webhook.is_active == True,  # noqa: E712
        ).all()

    _budget = budget if budget is not None else NotifyBudget.from_settings()

    notification_svc = NotificationService(db)
    alert_count = 0
    for event in events:
        alert_type, title, message = event[:3]
        movement_id = event[3] if len(event) > 3 else None
        for recipient in recipients:
            alert = Alert(
                lawyer_id=recipient.id,
                case_id=case.id,
                movement_id=movement_id,
                type=alert_type,
                title=title,
                message=message,
                created_at=datetime.utcnow(),
            )
            db.add(alert)
            db.flush()  # assign alert.id before dispatch/logging reference it
            alert_count += 1
            if not _budget.exhausted():
                try:
                    notification_svc.notify_deadline_alert(
                        alert, case, recipient, recipient_webhooks[recipient.id],
                    )
                except Exception as exc:
                    logger.error(
                        "Failed to dispatch deadline alert for case %s "
                        "recipient %s: %s",
                        case.id, recipient.id, exc,
                    )
                _budget.decrement()

    return alert_count


def poder_obligation_is_ours(
    db: Session, case: Case, row, today: Optional[date] = None
):
    """The "Previo a proveer" movement when the ratification obligation behind
    ``row`` is provably the firm's own, else ``None``.

    HEURISTIC (see ``poder_deadline``): the obligation is ours when the
    ``Previo a proveer`` comes after an excepciones filing AND the firm is on
    the ejecutado's side (``_firm_side``; it defaults to "demandado" when the
    side is unknown, so an unknown side errs toward alerting). ``row`` must be
    the case's ACTIVE, automatic ``acreditar_poder_3d`` row, not yet expired.
    Shared by ``emit_ratification_alert`` and the plazo semaforo so both agree
    on whose obligation it is.
    """
    from app.services.deadline_engine import _firm_side
    from app.services.poder_deadline import (
        find_poder_obligation,
        responds_to_excepciones_filing,
    )

    if row is None or row.source_movement_id is None:
        return None
    if row.due_date < (today or _today_chile()):
        return None

    movements = (
        db.query(Movement)
        .filter(Movement.case_id == case.id)
        .order_by(Movement.movement_date.asc(), Movement.id.asc())
        .all()
    )
    obligation = find_poder_obligation(movements)
    if obligation is None or obligation.fulfilled:
        return None
    trigger = obligation.trigger
    if getattr(trigger, "id", None) != row.source_movement_id:
        return None
    if not responds_to_excepciones_filing(movements, trigger):
        return None
    if _firm_side(db, case) == "demandante":
        return None
    return trigger


def emit_ratification_alert(
    db: Session,
    case: Case,
    *,
    budget: Optional[NotifyBudget] = None,
    today: Optional[date] = None,
) -> int:
    """Alert the firm of a FATAL "ratificar firma" plazo that is provably its own.

    Whose obligation it is: see ``poder_obligation_is_ours``. Runs OUTSIDE the
    semáforo: the plazo type stays informational, so this never touches
    ``semaforo`` / ``next_deadline_at``. It requires an ACTIVE, not yet expired
    plazo row, so already-fulfilled or long-lapsed obligations (the backlog at
    first deploy) do not fire. De-duplicated per obligation by the trigger
    movement id stored in ``Alert.movement_id``. Never raises.
    """
    try:
        from app.core.deadlines_config import DeadlineType
        from app.models.case_deadline import CaseDeadline

        row = (
            db.query(CaseDeadline)
            .filter(
                CaseDeadline.case_id == case.id,
                CaseDeadline.deadline_type == DeadlineType.ACREDITAR_PODER_3D.value,
                CaseDeadline.status == "active",
                CaseDeadline.is_manual == False,  # noqa: E712
            )
            .order_by(CaseDeadline.id.desc())
            .first()
        )
        trigger = poder_obligation_is_ours(db, case, row, today)
        if trigger is None:
            return 0

        already = (
            db.query(Alert.id)
            .filter(
                Alert.case_id == case.id,
                Alert.type == "ratificar_firma",
                Alert.movement_id == trigger.id,
            )
            .first()
        )
        if already is not None:
            return 0

        tribunal = case.court.name if case.court else "tribunal no especificado"
        due = row.due_date.strftime("%d/%m/%Y")
        return _fan_out_case_alerts(
            db,
            case,
            [(
                "ratificar_firma",
                f"⏰ Ratificar firma: plazo fatal en causa {case.rol}",
                f"El tribunal ({tribunal}) ordenó ratificar la firma / acreditar "
                f"poder en la causa {case.rol} antes del {due} (3 días hábiles). "
                "Apercibimiento: tener por no presentado el escrito; si es el de "
                "excepciones, se pierde la defensa.",
                trigger.id,
            )],
            budget=budget,
        )
    except Exception:
        logger.exception(
            "emit_ratification_alert failed for case_id=%s", getattr(case, "id", "?")
        )
        return 0


@contextmanager
def _expire_on_commit_disabled(db: Session):
    """Disable ``expire_on_commit`` on *db* for the block, then restore it."""
    original = db.expire_on_commit
    db.expire_on_commit = False
    try:
        yield
    finally:
        db.expire_on_commit = original


def _maybe_recompute_deadlines(
    db: Session,
    case: Case,
    *,
    budget: Optional[NotifyBudget] = None,
    loaded: Optional[LoadedMovements] = None,
) -> None:
    """Recompute procedural deadlines for *case* after a movement sync, then
    fan out a ROJO-entry / fatal-deadline alert on a qualifying transition.

    Called from inside the _do_fetch closure in detect_and_sync_movements,
    from sync_via_consulta, and from IngestService.ingest_movements. Only
    processes civil competencia; silently returns for all others.
    Never re-raises — a deadline computation OR alert-emission failure must
    NOT abort the surrounding sync/ingest transaction.

    Args:
        db:     Active SQLAlchemy session (shared with the sync transaction).
        case:   Case ORM instance (already flushed, not yet committed).
        budget: Optional shared NotifyBudget (ADR-005) — when the caller
                already tracks a per-sync-cycle budget (movements + entity
                alerts), pass it through so deadline alerts drain the same
                pool instead of getting their own independent cap.
        loaded: Optional out-parameter that receives the case's movements as
                the engine loaded them, so the matriz classification can reuse
                them instead of querying again.
    """
    if (case.competencia or "").lower() != "civil":
        return
    if is_medida_prejudicial(case.procedure):
        # Neutral row: no plazos, so no deadline/ratification alert fan-out.
        try:
            DeadlineEngine.neutralize_medida_prejudicial(db, case)
        except Exception:
            logger.exception(
                "medida prejudicial neutralization failed for case_id=%s; "
                "sync continues",
                getattr(case, "id", "?"),
            )
        return
    try:
        # `loaded` is only forwarded when asked for, so every other caller keeps
        # the exact two-argument call it always made.
        transition = (
            DeadlineEngine.recompute_case(db, case)
            if loaded is None
            else DeadlineEngine.recompute_case(db, case, loaded=loaded)
        )
    except Exception:
        logger.exception(
            "_maybe_recompute_deadlines failed for case_id=%s; "
            "deadline computation skipped — sync continues",
            getattr(case, "id", "?"),
        )
        return

    try:
        emit_deadline_alerts(db, case, transition, budget=budget)
    except Exception:
        logger.exception(
            "emit_deadline_alerts failed for case_id=%s; "
            "alert skipped — sync continues",
            getattr(case, "id", "?"),
        )

    emit_ratification_alert(db, case, budget=budget)  # never raises


def _maybe_classify_matriz(
    db: Session,
    case: Case,
    *,
    mapping_cache: MatrizMappingCache,
    movements: Optional[list] = None,
) -> None:
    """Recompute the matriz de clasificación (M1/M2/M3) for *case* after a
    movement sync — same call-site pattern as ``_maybe_recompute_deadlines``.

    Only processes civil competencia; silently returns for all others.
    ``mapping_cache`` must be loaded ONCE per sync/ingest run (see call
    sites) and shared across every case it processes — reloading it per
    case would turn the reference-table lookups into an N+1. Never
    re-raises — a classification failure must NOT abort the surrounding
    sync/ingest transaction (``classify_case`` itself is also crash-proof;
    this wrapper mirrors the sync-pipeline's defense-in-depth style).

    Args:
        db:            Active SQLAlchemy session (shared with the sync transaction).
        case:          Case ORM instance (already flushed, not yet committed).
        mapping_cache: Preloaded ``MatrizMappingCache`` for this run.
        movements:     Optional — ALL of the case's movements, already loaded
                       (see ``LoadedMovements``); the latest is then picked in
                       Python instead of queried. ``None`` keeps the query.
    """
    if (case.competencia or "").lower() != "civil":
        return
    try:
        result = classify_case(
            db, case, mapping_cache=mapping_cache, movements=movements
        )
    except Exception:
        logger.exception(
            "_maybe_classify_matriz failed for case_id=%s; "
            "matriz classification skipped — sync continues",
            getattr(case, "id", "?"),
        )
        return

    case.matriz = result.matriz
    case.matriz_etapa = result.matriz_etapa
    case.matriz_origen = result.origen
    case.matriz_computed_at = datetime.utcnow()


def _count_connection_reset(exc: BaseException) -> None:
    """Measurement only: count a ``net::ERR_CONNECTION_RESET``. Never raises."""
    try:
        if "ERR_CONNECTION_RESET" in str(exc):
            from app.services import pjud_metrics

            pjud_metrics.record_rejection(pjud_metrics.KIND_CONNECTION_RESET, "detail")
    except Exception:  # noqa: BLE001
        pass


def _is_transient_navigation_error(exc: BaseException) -> bool:
    """True when *exc* means the page did not load (retry, never re-auth).

    ``TransientNavigationError`` is the scraper's explicit verdict. An open
    ``pjud-detail`` circuit (``CircuitOpenError``) means PJUD is failing for
    everyone right now — same class of problem, and the backoff here
    (10+20+40s) outlasts the breaker's recovery window so the last retry probes
    the half-open circuit. Raw Playwright errors are matched on text
    (``net::ERR_*``, goto timeouts, closed target). Session/Shape errors and the
    per-case ``asyncio.TimeoutError`` are never transient here — they have their
    own handlers.
    """
    if isinstance(exc, (TransientNavigationError, CircuitOpenError)):
        return True
    if isinstance(
        exc, (SessionExpiredError, SessionNotAuthenticatedError, asyncio.TimeoutError)
    ):
        return False
    return bool(_TRANSIENT_NAV_ERROR_RE.search(str(exc)))


def _log_batch_end(
    *,
    lawyer_id: int,
    end_reason: str,
    processed: int,
    selected: int,
    started_at: float,
    movements_new: int,
    alerts_created: int,
    errors: int,
) -> None:
    """Emit the single closing line of a detail batch, with the explicit reason.

    ``end_reason`` is one of: ``no_more_cases`` (every selected case was
    processed and the selection was smaller than the cap), ``batch_size`` (every
    selected case was processed and the selection hit DETAIL_BATCH_SIZE, so more
    may be waiting), ``no_cases`` (nothing selected), ``time_cap`` (the 55 min
    rotation), ``pjud_account_limit`` (PJUD's ~60 min per-account limit),
    ``consecutive_timeouts``, ``consecutive_transient_failures``,
    ``shape_challenge``, ``shape_cooldown``, ``session_expired``.

    One line per batch (per lawyer), never per case. Only ids and counters.
    """
    logger.info(
        "detect_and_sync_movements: done — %d new movements, %d alerts, %d errors; "
        "end_reason=%s cases=%d/%d elapsed=%s lawyer_id=%s",
        movements_new,
        alerts_created,
        errors,
        end_reason,
        processed,
        selected,
        format_duration(time.monotonic() - started_at),
        lawyer_id,
    )


async def detect_and_sync_movements(
    db: Session,
    scraper,
    pjud_session,
    lawyer_id: int,
    api_cases: list,
    rol: Optional[str] = None,
    selected_cases: Optional[list] = None,
    delay_between_fetches: float = 0.0,
    reauth_callback: Optional[Callable[[], Awaitable[Optional["PJUDSession"]]]] = None,
    batch_size_cap: Optional[int] = None,
) -> Tuple[int, int, List[str]]:
    """Fetch case details for selected cases and sync new movements to the database.

    This is the canonical movement-detection implementation shared by the
    ``POST /sync`` endpoint (on-demand) and the scheduled worker (autonomous).
    Keeping a single implementation ensures one code path to test and maintain.

    Selection precedence:
    - If *selected_cases* is provided, it is used directly (scheduler rotation path).
    - Otherwise selection is governed by ``_select_cases_for_movement_check``:
      - If *rol* is given, only that case is fetched (targeted/on-demand mode).
      - Otherwise, at most ``MOVEMENT_CHECK_DEFAULT_MAX`` cases from the front of
        the list are fetched (rate-limit-friendly default).

    After each successful ``get_case_detail`` call, ``db_case.last_detail_checked_at``
    is advanced to the current UTC time so the rotation scheduler knows which cases
    were recently checked.  A case-specific error (non-session) also advances the
    timestamp so a persistently-failing case rotates to the back and does not block
    the batch every run.

    Notifications are dispatched automatically by ``SyncService.sync_movements``
    via the existing ``NotificationService`` path (email + HMAC webhooks).

    Args:
        db: Active SQLAlchemy session.
        scraper: Scraper instance with ``get_case_detail(session, case_token)``.
        pjud_session: Active ``PJUDSession`` used for authenticated scraping.
        lawyer_id: Owner of the cases being checked.
        api_cases: List of PJUDCase objects returned by ``get_my_cases``.
        rol: Optional ROL filter — when set, only that case is detail-fetched
            (on-demand path; ignored when *selected_cases* is provided).
        selected_cases: When provided by the scheduler, use this pre-selected
            list directly and bypass the internal ``_select_cases_for_movement_check``
            call.  The ROL-targeted on-demand path passes ``None`` here.
        delay_between_fetches: Seconds to sleep between consecutive detail
            fetches.  Use ``0.0`` (default) for on-demand endpoint calls; use
            a positive value (e.g. ``2.0``) in scheduled workers to be
            considerate toward the PJUD infrastructure.
        reauth_callback: Optional async callable ``() -> Optional[PJUDSession]``
            injected by the scheduler.  When a ``SessionExpiredError`` or
            ``SessionNotAuthenticatedError`` is caught, this callback is invoked
            once to obtain a fresh session.  If it returns ``None`` or raises,
            the batch stops gracefully (remaining cases deferred to the next
            run).  If it returns a valid session, the current case is retried
            once with the new session.  ``last_detail_checked_at`` is NEVER
            advanced on a session error — session failure is not the case's
            fault, and the rotation position must be preserved for the retry.
            NOTE: this callback is NEVER invoked for a ``ShapeChallengeError``
            — see below.  If the retry on the fresh session fails again with
            ``SessionExpiredError`` (empty detail shell), that is PJUD's
            per-account detail throttle (``PJUD_DETAIL_THROTTLE_REASON``):
            the batch stops without a second re-auth and without touching
            the vault.  A ``SessionNotAuthenticatedError`` on the retry is a
            genuine auth failure and keeps the "second session expiry" stop.

    Closing line:
        Every call ends with ONE log line carrying ``end_reason=`` (see
        ``_log_batch_end``) so the reason a batch stopped is stated, not
        deduced. *batch_size_cap* is the ``DETAIL_BATCH_SIZE`` the selection was
        cut at; it is only used to tell ``batch_size`` from ``no_more_cases`` in
        that line and never changes what is fetched.

    Proactive rotation:
        The detail loop stops on its own once ``DETAIL_BATCH_MAX_SECONDS``
        (55 min) have elapsed since it started, appending
        ``DETAIL_ROTATION_REASON_TEMPLATE`` — a planned stop, not an error.
        Remaining cases keep ``last_detail_checked_at`` untouched, so the
        rotation (``last_detail_checked_at ASC NULLS FIRST``) serves them first
        next cycle.  The listing phase is not subject to the cap.

    Shape/TSPD handling:
        A ``ShapeChallengeError`` (subclass of ``SessionNotAuthenticatedError``)
        is caught SEPARATELY and BEFORE the generic session-error handling
        above.  Shape/TSPD flags the egress IP's behavioral reputation — it is
        a station-wide rate/behavioral block, not a per-session expiry.
        Reauthenticating and retrying within seconds (as we do for a genuine
        session expiry) would hammer the flagged IP again during its
        reputation-cooldown window and deepen the block.  On a Shape
        challenge: ``reauth_callback`` is NOT called, the case is NOT
        retried, the process-global ``ShapeCooldown`` (see
        ``app.services.shape_cooldown``) is tripped, and the batch aborts
        immediately (movements synced before the block are still returned).
        Also: if ``ShapeCooldown.active()`` at entry, this function skips all
        detail work for the whole batch and returns early — a Shape hit
        while processing one lawyer backs off every other lawyer's cycle
        too, since Shape flags the shared egress IP.

    Returns:
        Tuple of ``(movements_new, alerts_created, errors)`` where *errors* is
        a list of human-readable strings for any case whose fetch or processing
        failed (the function never raises — errors are accumulated instead).
    """
    movements_new: int = 0
    alerts_created: int = 0
    errors: List[str] = []

    batch_started_monotonic = time.monotonic()
    processed = 0
    end_reason = "no_more_cases"

    shape_cooldown = get_shape_cooldown()
    if shape_cooldown.active():
        logger.warning(
            "detect_and_sync_movements: in Shape cooldown, %.0fs remaining; "
            "skipping PJUD detail work (lawyer_id=%s)",
            shape_cooldown.remaining(),
            lawyer_id,
        )
        _log_batch_end(
            lawyer_id=lawyer_id, end_reason="shape_cooldown", processed=0,
            selected=len(selected_cases) if selected_cases is not None else 0,
            started_at=batch_started_monotonic, movements_new=0, alerts_created=0,
            errors=0,
        )
        return movements_new, alerts_created, errors

    if selected_cases is not None:
        cases_for_check = selected_cases
    else:
        cases_for_check = _select_cases_for_movement_check(api_cases, rol=rol)

    if not cases_for_check:
        if rol:
            logger.warning(
                "detect_and_sync_movements: rol=%s not found in results; "
                "skipping movement detection",
                rol,
            )
        elif selected_cases is not None:
            logger.warning(
                "detect_and_sync_movements: rotation batch produced 0 live cases "
                "(lawyer_id=%s) — possible ghost/stale rows",
                lawyer_id,
            )
    else:
        if selected_cases is not None:
            cap_msg = f"rotation batch of {len(cases_for_check)} cases"
        elif rol:
            cap_msg = f"rol={rol}"
        else:
            cap_msg = f"first {len(cases_for_check)} of {len(api_cases)} cases"
        logger.info("detect_and_sync_movements: fetching movements for %s", cap_msg)

    # Coverage / progress log — emitted once per batch so operators can gauge
    # rotation throughput and spot starvation before it becomes a problem.
    logger.info(
        "detect_and_sync_movements: batch=%d / total_api=%d; oldest_unchecked=%s",
        len(cases_for_check),
        len(api_cases),
        _oldest_unchecked_label(db, lawyer_id),
    )

    sync_svc = SyncService(db)
    # Loaded ONCE for the whole batch (see _maybe_classify_matriz) — every
    # case in this run shares it, no per-case reference-table queries.
    matriz_cache = MatrizMappingCache.load(db)

    # Consecutive per-case timeouts; reset on any success (see MAX_CONSECUTIVE_TIMEOUTS).
    consecutive_timeouts = 0
    # Consecutive cases that exhausted their transient-navigation retries; reset
    # on any success (see MAX_CONSECUTIVE_TRANSIENT_FAILURES).
    consecutive_transient = 0

    # Detail-loop clock for the proactive rotation cap (see DETAIL_BATCH_MAX_SECONDS).
    # The listing phase ran before this function; only detail time counts.
    batch_started_at = DETAIL_BATCH_CLOCK()

    # ONE NotificationService -- and therefore ONE SMTP connection -- for the
    # whole batch. It used to be built inside the per-case `_do_fetch` closure,
    # so a batch of 80 causas opened 80 connections; combined with a fresh
    # connection per email that made `email` 51-55% of the cycle (measured
    # 2026-10-12, ~3.4s per email over 407 emails). Closed before the return.
    notification_svc = NotificationService(db)

    for api_case in cases_for_check:
        # Egress guard (cached 5 min): checked BEFORE any PJUD request of this
        # iteration, so nothing is sent once the egress IP is known forbidden.
        egress_ok, egress_ip, egress_reason = await asyncio.to_thread(
            egress_allowed_cached
        )
        if not egress_ok:
            logger.warning(
                "detect_and_sync_movements: egress %s (ip=%s); stopping batch "
                "before %s (lawyer_id=%s)",
                egress_reason, egress_ip, api_case.rol, lawyer_id,
            )
            errors.append(f"{EGRESS_REASON_PREFIX}: {egress_ip or 'desconocida'}")
            end_reason = "egress"
            break

        elapsed = DETAIL_BATCH_CLOCK() - batch_started_at
        if elapsed >= DETAIL_BATCH_MAX_SECONDS:
            # Not an error and not the cases' fault: nothing is advanced, the
            # remaining cases stay stale and lead the next rotation batch.
            elapsed_minutes = int(elapsed // 60)
            logger.info(
                "detect_and_sync_movements: proactive rotation after %d min of "
                "detail (cap %d min, PJUD account limit ~60 min); stopping batch "
                "before %s (lawyer_id=%s)",
                elapsed_minutes,
                DETAIL_BATCH_MAX_SECONDS // 60,
                api_case.rol,
                lawyer_id,
            )
            errors.append(
                DETAIL_ROTATION_REASON_TEMPLATE.format(minutes=elapsed_minutes)
            )
            end_reason = "time_cap"
            break

        if not api_case.case_token:
            logger.debug(
                "detect_and_sync_movements: no case_token for %s, skipping",
                api_case.rol,
            )
            continue

        # Resolve DB case BEFORE the try block so the except branch can reference
        # it to advance last_detail_checked_at even on failure (rotation fairness).
        normalized_rol = api_case.rol.strip().upper()
        db_case = _pick_db_case_for_api_case(db, lawyer_id, normalized_rol, api_case)

        async def _do_fetch() -> Tuple[int, int]:
            """Run ``_do_fetch_inner`` with ``expire_on_commit`` off.

            Same pattern as ``SyncService.sync_cases``: the per-case work
            commits more than once (after the movements, then after the
            entities/documents/deadlines), and every commit would otherwise
            expire the case, lawyer and court objects it just loaded, so the
            next attribute access re-SELECTs them - round-trips of ~137 ms each
            for rows that did not change. Restored in ``finally`` to whatever
            the caller had, even when the case fails or is cancelled.
            """
            with _expire_on_commit_disabled(db):
                return await _do_fetch_inner()

        async def _do_fetch_inner() -> Tuple[int, int]:
            """Fetch case detail, sync movements/entities/documents for *api_case*.

            Reads ``pjud_session`` from the enclosing scope so that reassigning
            ``pjud_session = new_session`` in the outer ``except`` block is
            immediately visible to a subsequent retry call.

            Returns:
                ``(movements_new_delta, alerts_created_delta)``
            """
            from app.scrapper.pjud.resilience.integration import resilient_call
            # Hard timeout scoped to JUST the browser fetch (panel + detail) — the
            # op that hangs on an unresponsive Shape/PJUD page (page.evaluate /
            # page.goto have no native timeout). Document downloads run AFTER this
            # and must NOT share this per-case budget, or a legitimately slow
            # multi-document case is falsely killed. They are NOT unprotected
            # though: retry/rate-limit resilience does not bound a call that never
            # returns (that is what froze the station), so each download carries
            # its own per-DOCUMENT budget (DOCUMENT_DOWNLOAD_TIMEOUT_SECONDS).
            # Documents are fetched one at a time, so every one starts a fresh
            # clock and a case with many documents is not penalised.
            detail = await asyncio.wait_for(
                resilient_call(
                    "detail",
                    lambda: scraper.get_case_detail(
                        session=pjud_session, case_token=api_case.case_token
                    ),
                ),
                timeout=PER_CASE_DETAIL_TIMEOUT_SECONDS,
            )

            scraped_movements = convert_api_movements_to_scraped([
                {
                    "folio": m.folio,
                    "fecha": m.fecha,
                    "tipo_tramite": m.tipo_tramite,
                    "descripcion": m.descripcion,
                    "etapa": m.etapa,
                    "foja": m.foja,
                    "tiene_documento": m.tiene_documento,
                }
                for m in detail.movements
            ])

            if not db_case:
                logger.warning(
                    "detect_and_sync_movements: DB case not found for "
                    "rol=%s lawyer=%s; movements and entity sync skipped",
                    api_case.rol,
                    lawyer_id,
                )
                return 0, 0

            # Hoist lawyer + webhooks once (used by both movements and entities).
            case_lawyer = db.query(Lawyer).filter(
                Lawyer.id == db_case.lawyer_id
            ).first()
            case_webhooks: list = []
            if case_lawyer:
                case_webhooks = db.query(Webhook).filter(
                    Webhook.lawyer_id == case_lawyer.id,
                    Webhook.is_active == True,  # noqa: E712
                ).all()

            # Shared budget across movements + all entity types (ADR-005).
            shared_budget = NotifyBudget.from_settings()

            new_count = 0
            alert_count = 0
            # Every stored row the upserts load, reused by the reconciliation (S5).
            stored_movements: list = []
            stored_litigantes: list = []

            # 1. Sync movements (with shared budget).
            if scraped_movements:
                new_count, alert_count = sync_svc.sync_movements(
                    case_id=int(db_case.id),
                    scraped_movements=scraped_movements,
                    budget=shared_budget,
                    notification_svc=notification_svc,
                    loaded=stored_movements,
                )
                logger.info(
                    "detect_and_sync_movements: %s → %d new movements, %d alerts",
                    api_case.rol,
                    new_count,
                    alert_count,
                )

            # 2. Sync entity types in priority order (S1-T12 + S2-T03).
            # Litigantes are stored but SILENT (ADR-004); the rest alert + notify.
            escrito_rows = None
            for entity_list, spec in [
                (detail.litigantes, SPEC_LITIGANTE),
                (detail.notificaciones, SPEC_NOTIFICACION),
                (detail.escritos, SPEC_ESCRITO),
                (detail.exhortos, SPEC_EXHORTO),
            ]:
                synced = _sync_entities(
                    db,
                    int(db_case.id),
                    entity_list,
                    spec,
                    case=db_case,
                    lawyer=case_lawyer,
                    webhooks=case_webhooks,
                    notification_svc=notification_svc,
                    budget=shared_budget,
                    loaded=stored_litigantes if spec is SPEC_LITIGANTE else None,
                )
                if spec is SPEC_LITIGANTE:
                    clear_patrocinio_if_firm_litigante(db, db_case)
                if spec is SPEC_ESCRITO:
                    escrito_rows = synced

            # 2b. Reconcile against this verified detail (S5): rows the case had
            # that it lacks are foreign. Before the documents and the deadline/
            # matriz recompute, so both see the cleaned case. expire_on_commit is
            # off here, so the rows the upserts loaded are still fresh (no query).
            from app.services.reconciliacion_tribunal import reconciliar_caso

            reconciliar_caso(
                db,
                db_case,
                detail,
                movimientos=stored_movements if scraped_movements else None,
                litigantes=stored_litigantes,
            )

            # 3. Persist document tokens (Slice 1 — S1-T13).
            # Must run after sync_movements so that Movement rows exist for
            # the folio-based lookup inside persist_from_detail.
            persisted_docs = DocumentPersistenceService().persist_from_detail(
                detail, int(db_case.id), db, escrito_rows=escrito_rows
            )

            # Mark this case as detail-checked so the rotation scheduler
            # advances it to the back of the queue for the next run.
            # Runs even on 0-movement fetches — guarantees full-cycle coverage.
            _mark_detail_checked(db, lawyer_id, db_case)

            # Recompute procedural deadlines (civil only; flush-only; never raises).
            # Shares this call's NotifyBudget (ADR-005) so a ROJO-entry/fatal
            # alert drains the same per-sync-cycle pool as movements/entities.
            # The engine hands back the movements it already loaded, so the
            # matriz classification below needs no query of its own.
            loaded_movements = LoadedMovements()
            _maybe_recompute_deadlines(
                db, db_case, budget=shared_budget, loaded=loaded_movements
            )

            # Recompute matriz de clasificación (civil only; flush-only; never raises).
            _maybe_classify_matriz(
                db,
                db_case,
                mapping_cache=matriz_cache,
                movements=loaded_movements.movements,
            )

            # Commit entity upserts + document tokens + mark-checked + deadlines.
            # (sync_movements already committed its own changes.)
            db.commit()

            # 4. Synchronous document download (Slice 2 — S2-T6).
            # MUST run in this same sync task while the live browser page and
            # freshly-parsed JWT tokens are still valid (1-hour expiry window).
            # Year floor: only download docs for recent cases (DOC_DOWNLOAD_MIN_YEAR);
            # older cases are still detailed, their docs just stay in PJUD.
            pending_docs = (
                _docs_to_download(db_case.rol, persisted_docs)
                if settings.DOC_DOWNLOAD_ENABLED and persisted_docs
                else []
            )
            if pending_docs:
                from app.services.document_downloader import (
                    DocumentDownloader,
                    AsyncSleepLimiter,
                )
                from app.services.storage_service import StorageService, get_storage_backend

                # "failed" docs are included so transient download failures are
                # retried on the next scheduled run.
                pending_docs = _cap_historical_documents(
                    pending_docs,
                    recent_days=settings.DOC_RECENT_DAYS,
                    cap=settings.DOC_MAX_PER_CASE,
                    rol=api_case.rol,
                    historical_enabled=settings.DOC_HISTORICAL_ENABLED,
                )
                if pending_docs:
                    storage_svc = StorageService(get_storage_backend(settings))
                    await DocumentDownloader().download_and_store(
                        pending_docs=pending_docs,
                        scraper=scraper,
                        pjud_session=pjud_session,
                        db=db,
                        storage_service=storage_svc,
                        limiter=AsyncSleepLimiter(delay=settings.DOCUMENT_INTER_DELAY),
                        enabled=True,
                    )

            return new_count, alert_count

        async def _fetch_with_transient_retry() -> Tuple[int, int]:
            """Run ``_do_fetch``, retrying transient navigation failures in place.

            Backoff follows ``TRANSIENT_NAV_BACKOFF_SECONDS``; no re-auth is
            involved because the session is not the problem. When the retries
            are exhausted the failure surfaces as ``TransientNavigationError``
            (raw Playwright errors are wrapped) so the caller has ONE branch.
            Any other exception propagates untouched on the first occurrence.
            """
            for attempt, delay in enumerate(TRANSIENT_NAV_BACKOFF_SECONDS, start=1):
                try:
                    return await _do_fetch()
                except Exception as exc:
                    if not _is_transient_navigation_error(exc):
                        raise
                    _count_connection_reset(exc)
                    # Partial rows from the aborted attempt must not leak into
                    # the retry's commit; the live page may also be poisoned.
                    try:
                        db.rollback()
                    except Exception:
                        pass
                    scraper._panel_loaded = False
                    logger.warning(
                        "detect_and_sync_movements: transient navigation failure for "
                        "lawyer_id=%s rol=%s (attempt %d/%d), retrying in %.0fs: %s",
                        lawyer_id,
                        api_case.rol,
                        attempt,
                        TRANSIENT_NAV_MAX_ATTEMPTS,
                        delay,
                        exc,
                    )
                    with timed("waits"):
                        await asyncio.sleep(delay)
            try:
                return await _do_fetch()
            except TransientNavigationError:
                raise
            except Exception as exc:
                if not _is_transient_navigation_error(exc):
                    raise
                raise TransientNavigationError(
                    url=getattr(exc, "url", "") or "?", reason=str(exc)
                ) from exc

        processed += 1
        try:
            delta_m, delta_a = await _fetch_with_transient_retry()
            movements_new += delta_m
            alerts_created += delta_a
            shape_cooldown.clear()
            consecutive_timeouts = 0
            consecutive_transient = 0

        except ShapeChallengeError as shape_exc:
            # Shape/TSPD flags the egress IP's behavioral reputation — it is a
            # station-wide RATE/behavioral block, not a per-session expiry.
            # Reauth + immediate retry (the SessionExpiredError path below)
            # would hammer the flagged IP again during its reputation-cooldown
            # window and deepen the block. Do NOT reauth, do NOT retry: trip
            # the station-wide cooldown and abort this lawyer's batch outright.
            cooldown_seconds = shape_cooldown.trip()
            logger.error(
                "detect_and_sync_movements: Shape/TSPD challenge detected for "
                "lawyer_id=%s rol=%s — tripping station-wide cooldown for "
                "%.0fs, aborting batch: %s",
                lawyer_id,
                api_case.rol,
                cooldown_seconds,
                shape_exc,
            )
            # Not the case's fault — preserve rotation position, same as a
            # genuine session error.
            errors.append(
                f"Shape/TSPD challenge detected processing {api_case.rol}; "
                f"station-wide cooldown tripped for {cooldown_seconds:.0f}s; "
                "batch stopped"
            )
            end_reason = "shape_challenge"
            break

        except TransientNavigationError as nav_exc:
            # The page did not load even after TRANSIENT_NAV_MAX_ATTEMPTS tries.
            # Not an auth problem (no re-auth) and not the case's fault (keep its
            # rotation position): count ONE error and move on to the next case.
            try:
                db.rollback()
            except Exception:
                pass
            scraper._panel_loaded = False
            consecutive_transient += 1
            logger.error(
                "detect_and_sync_movements: navigation failed for lawyer_id=%s rol=%s "
                "after %d attempts (%d consecutive cases): %s",
                lawyer_id,
                api_case.rol,
                TRANSIENT_NAV_MAX_ATTEMPTS,
                consecutive_transient,
                nav_exc.reason,
            )
            errors.append(
                f"Fallo de navegación (red/PJUD) procesando {api_case.rol} tras "
                f"{TRANSIENT_NAV_MAX_ATTEMPTS} intentos: {nav_exc.reason}"
            )
            if consecutive_transient >= MAX_CONSECUTIVE_TRANSIENT_FAILURES:
                logger.error(
                    "detect_and_sync_movements: %d consecutive transient navigation "
                    "failures (lawyer_id=%s) — network/PJUD unavailable, stopping batch",
                    consecutive_transient,
                    lawyer_id,
                )
                errors.append(
                    f"Red o PJUD no disponible: {consecutive_transient} fallos de "
                    "navegación consecutivos; lote detenido"
                )
                end_reason = "consecutive_transient_failures"
                break

        except (SessionExpiredError, SessionNotAuthenticatedError) as session_exc:
            logger.warning(
                "detect_and_sync_movements: session error for lawyer_id=%s rol=%s: %s",
                lawyer_id,
                api_case.rol,
                session_exc,
            )
            # Session failure is NOT the case's fault.  Do NOT advance
            # last_detail_checked_at — preserve the rotation position so this
            # case is retried on the next batch with a fresh session.
            new_session = None
            if reauth_callback is not None:
                try:
                    new_session = await reauth_callback()
                except Exception as reauth_exc:
                    logger.error(
                        "detect_and_sync_movements: reauth failed: %s", reauth_exc
                    )

            if new_session is None:
                logger.warning(
                    "detect_and_sync_movements: stopping batch — "
                    "session expired and no reauth available (lawyer_id=%s, rol=%s)",
                    lawyer_id,
                    api_case.rol,
                )
                errors.append(
                    f"Session expired processing {api_case.rol}; batch stopped"
                )
                end_reason = "session_expired"
                break

            # Reauth succeeded — update the local session reference and retry once.
            pjud_session = new_session
            try:
                delta_m, delta_a = await _fetch_with_transient_retry()
                movements_new += delta_m
                alerts_created += delta_a
                shape_cooldown.clear()
                consecutive_transient = 0
            except ShapeChallengeError as shape_retry_exc:
                # The retry (after a successful reauth) itself hit a Shape
                # challenge — same treatment as the first-attempt case: no
                # further retry, trip the cooldown, abort.
                cooldown_seconds = shape_cooldown.trip()
                logger.error(
                    "detect_and_sync_movements: Shape/TSPD challenge on retry "
                    "for lawyer_id=%s rol=%s — tripping station-wide cooldown "
                    "for %.0fs, aborting batch: %s",
                    lawyer_id,
                    api_case.rol,
                    cooldown_seconds,
                    shape_retry_exc,
                )
                errors.append(
                    f"Shape/TSPD challenge detected on retry for {api_case.rol}; "
                    f"station-wide cooldown tripped for {cooldown_seconds:.0f}s; "
                    "batch stopped"
                )
                end_reason = "shape_challenge"
                break
            except SessionExpiredError as throttle_exc:
                # The retry ran on a brand-new, successfully authenticated
                # session and the modal STILL came back as an empty shell: that
                # is PJUD's per-account detail limit, not a session problem (see
                # PJUD_DETAIL_THROTTLE_REASON). Credentials are fine — no second
                # re-auth, no vault record; stop this lawyer's batch and move on.
                logger.warning(
                    "detect_and_sync_movements: PJUD detail throttle — empty detail "
                    "right after a successful reauth; stopping batch "
                    "(lawyer_id=%s, rol=%s): %s",
                    lawyer_id,
                    api_case.rol,
                    throttle_exc,
                )
                errors.append(PJUD_DETAIL_THROTTLE_REASON)
                end_reason = "pjud_account_limit"
                break
            except SessionNotAuthenticatedError:
                # Login page / not authenticated on the retry: a genuine auth
                # problem, kept as today's "second session expiry" handling.
                logger.error(
                    "detect_and_sync_movements: second session expiry after reauth; "
                    "stopping batch (lawyer_id=%s, rol=%s)",
                    lawyer_id,
                    api_case.rol,
                )
                errors.append(
                    f"Session expired again on retry for {api_case.rol}; batch stopped"
                )
                end_reason = "session_expired"
                break
            except Exception as retry_exc:
                # Non-session error on retry — case-specific; advance timestamp.
                # Guard the rollback: a reaped connection (see the timeout handler)
                # would otherwise raise here and abort the whole batch.
                try:
                    db.rollback()
                except Exception:
                    pass
                is_timeout = isinstance(retry_exc, asyncio.TimeoutError)
                # A retry timeout can leave the live page renderer poisoned —
                # reset the panel cache so the next case reloads from scratch.
                if is_timeout:
                    scraper._panel_loaded = False
                if db_case is not None:
                    _mark_detail_checked(db, lawyer_id, db_case)
                    try:
                        db.commit()
                    except Exception:
                        try:
                            db.rollback()
                        except Exception:
                            pass
                # str(TimeoutError()) is empty; spell the timeout out so log-based
                # monitoring keyed on "per-case timeout" also catches this path.
                reason = (
                    f"per-case timeout ({PER_CASE_DETAIL_TIMEOUT_SECONDS:.0f}s)"
                    if is_timeout
                    else str(retry_exc)
                )
                logger.error(
                    "detect_and_sync_movements: retry failed for %s: %s",
                    api_case.rol,
                    reason,
                )
                errors.append(
                    f"Movement fetch failed on retry for {api_case.rol}: {reason}"
                )

        except asyncio.TimeoutError:
            # A per-case hard timeout fired (PER_CASE_DETAIL_TIMEOUT_SECONDS): an
            # await inside the scraper — typically page.evaluate/page.goto, which
            # have no native timeout — hung on an unresponsive PJUD/Shape page. A
            # hang is not an exception the block below can catch (the coroutine
            # never returns), so without this cutoff one bad case freezes the whole
            # batch. wait_for cancelled the coroutine; roll back its partial writes,
            # reset the panel cache so the NEXT case forces a fresh reload (the live
            # page renderer may be poisoned), advance the rotation timestamp so this
            # case drops to the back instead of re-hanging every run, then continue.
            # Guard the rollback: after a 60s idle stall the DB connection may have
            # been reaped server-side (documented Cloud-SQL-proxy behavior), and an
            # unguarded rollback against a dead connection would itself raise and
            # abort the whole batch — the exact freeze this cutoff exists to prevent.
            try:
                db.rollback()
            except Exception:
                pass
            scraper._panel_loaded = False
            if db_case is not None:
                _mark_detail_checked(db, lawyer_id, db_case)
                try:
                    db.commit()
                except Exception:
                    try:
                        db.rollback()
                    except Exception:
                        pass
            consecutive_timeouts += 1
            logger.error(
                "detect_and_sync_movements: per-case timeout (%.0fs) for "
                "lawyer_id=%s rol=%s — panel reset, rotated to back, continuing",
                PER_CASE_DETAIL_TIMEOUT_SECONDS,
                lawyer_id,
                api_case.rol,
            )
            errors.append(
                f"Per-case timeout ({PER_CASE_DETAIL_TIMEOUT_SECONDS:.0f}s) for "
                f"{api_case.rol}; rotated to back"
            )
            # Back-to-back timeouts = systemically wedged browser, not one bad
            # case; the panel reset won't help. Abort like the Shape path so the
            # next run restarts with a fresh session/page.
            if consecutive_timeouts >= MAX_CONSECUTIVE_TIMEOUTS:
                logger.error(
                    "detect_and_sync_movements: %d consecutive per-case timeouts "
                    "(lawyer_id=%s) — page/browser wedged, aborting batch",
                    consecutive_timeouts,
                    lawyer_id,
                )
                errors.append(
                    f"{consecutive_timeouts} consecutive per-case timeouts; batch stopped"
                )
                end_reason = "consecutive_timeouts"
                break

        except Exception as exc:
            # Log the ORIGINAL error first: every recovery step below (rollback,
            # attribute write on an expired ORM object, commit) can itself raise on
            # a dead connection and would otherwise hide the root cause.
            # ``api_case`` is a scraped dataclass, so ``.rol`` is safe to read.
            logger.error(
                "detect_and_sync_movements: failed to fetch/process for %s: %s",
                api_case.rol,
                exc,
                exc_info=True,
            )
            # Rollback any partial entity/alert rows flushed (but not yet committed)
            # during the try block.  Without this, the except's db.commit() would
            # silently persist half-written entity state alongside the mark-checked
            # UPDATE.  sync_movements already committed earlier — unaffected.
            db.rollback()
            # Infrastructure errors (e.g. the Mis Causas panel got torn down by a
            # prior detail navigation) are NOT case-specific — the case has real
            # detail we simply couldn't reach. Do NOT advance last_detail_checked_at
            # for these, so the case is retried instead of being falsely marked done.
            is_infra_error = any(
                marker in str(exc).lower()
                for marker in ("panel not loaded", "modal content empty")
            )
            if db_case is not None and not is_infra_error:
                # Case-specific error (detail parse, not-found, etc.). Advance so a
                # persistently-failing case rotates to the back and doesn't block
                # the rotation batch on every scheduled run.
                _mark_detail_checked(db, lawyer_id, db_case)
                try:
                    db.commit()
                except Exception:
                    db.rollback()
            errors.append(f"Movement fetch failed for {api_case.rol}: {str(exc)}")

        if delay_between_fetches > 0:
            # ±40% jitter so the cadence isn't machine-regular (anti-fingerprint).
            with timed("waits"):
                await asyncio.sleep(delay_between_fetches * random.uniform(0.6, 1.4))
    else:
        # The loop ran to its natural end (no break): say whether the selection
        # was cut by the batch size or simply ran out of cases.
        if not cases_for_check:
            end_reason = "no_cases"
        elif batch_size_cap is not None and len(cases_for_check) >= batch_size_cap:
            end_reason = "batch_size"

    _log_batch_end(
        lawyer_id=lawyer_id,
        end_reason=end_reason,
        processed=processed,
        selected=len(cases_for_check),
        started_at=batch_started_monotonic,
        movements_new=movements_new,
        alerts_created=alerts_created,
        errors=len(errors),
    )
    # Release the shared SMTP connection. A send that finds it dropped
    # reconnects on its own, so an exceptional path that skips this leaks one
    # idle connection the provider reaps -- it never costs an email.
    #
    # close() first sends the batch's movement digests (one email per lawyer),
    # so this is the end-of-batch flush point.
    notification_svc.close()

    return movements_new, alerts_created, errors


async def _consulta_case_detail(scraper, session, case, corte) -> Any | None:
    """``consulta_by_rol`` for ``case`` restricted to its own court; None when not found.

    The court's ``pjud_tribunal`` is posted when known (else "0") and its name lets
    the scraper pick the right row and verify the detail. A detail of another
    tribunal (ConsultaTribunalMismatch) is "not found": nothing of it is persisted.
    """
    court = case.court
    tribunal = str(court.pjud_tribunal) if court.pjud_tribunal is not None else "0"
    try:
        return await scraper.consulta_by_rol(
            session, case.rol, str(corte), tribunal=tribunal, court_name=court.name
        )
    except ConsultaTribunalMismatch as exc:
        logger.warning(
            "sync_via_consulta: rol=%s detail tribunal %r is not the case court %r; "
            "treated as not found",
            exc.rol, exc.found, exc.expected,
        )
        return None


async def sync_via_consulta(
    db: Session,
    lawyer: Lawyer,
    scraper,
    session,
    cases: list,
    *,
    dry_run: bool = False,
    reauth_callback: Optional[Callable[[], Awaitable[Optional[Any]]]] = None,
) -> Tuple[int, int, int, int]:
    """Persist movements for cases sourced from PJUD Consulta Unificada by rol.

    For each Case ORM object in ``cases``:

    - If ``consulta_by_rol`` returns ``None``: the case is reserved (not visible
      in the public consulta); sets ``case.consulta_reserved = True`` so the
      runner can route it to the Mis-Causas rotation. Does NOT advance
      ``last_detail_checked_at``.
    - If a ``PJUDCaseDetail`` is returned: persists movements, entities, and
      documents through the same pipeline used by ``detect_and_sync_movements``;
      clears ``case.consulta_reserved = False`` and advances
      ``last_detail_checked_at``.
    - If the court has no ``pjud_corte``: skips with a warning and counts as
      error. No crash.

    When ``dry_run=True``, no DB mutations or document downloads are performed.

    Returns:
        Tuple of (created_movements, alerts_created, reserved, errors).
    """
    created_movements: int = 0
    alerts_created: int = 0
    reserved: int = 0
    errors: int = 0

    sync_svc = SyncService(db)
    # Loaded ONCE for the whole batch (see _maybe_classify_matriz) — every
    # case in this run shares it, no per-case reference-table queries.
    matriz_cache = MatrizMappingCache.load(db)
    webhooks: list = (
        db.query(Webhook)
        .filter(Webhook.lawyer_id == lawyer.id, Webhook.is_active == True)
        .all()
    )
    notification_svc = NotificationService(db)

    for case in cases:
        # Identity for the failure log, captured inside the try while the session
        # is healthy: after a failed flush/commit the ORM attributes are expired
        # and reading them raises, which would make the failure log itself explode
        # (``getattr(..., default)`` only covers AttributeError).
        #
        # The capture CANNOT sit above the try: a connection already dead from a
        # previous iteration makes that read raise outside the handler, aborting
        # the whole batch instead of counting one failed case. Pre-seeded to None
        # so the log always has something to print, even if the capture is what
        # failed.
        case_id = case_rol = None
        try:
            case_id = case.id
            case_rol = case.rol
            corte = case.court.pjud_corte
            if corte is None:
                logger.warning(
                    "sync_via_consulta: case_id=%s rol=%s — court_id=%s has no "
                    "pjud_corte; skipping",
                    case.id, case.rol, case.court_id,
                )
                errors += 1
                continue

            try:
                detail = await _consulta_case_detail(scraper, session, case, corte)
            except ConsultaSessionExpired:
                if reauth_callback is not None:
                    new_session = await reauth_callback()
                    if new_session is None:
                        logger.error(
                            "sync_via_consulta: reauth returned None for case %s, skipping",
                            case.rol,
                        )
                        errors += 1
                        continue
                    session = new_session
                    try:
                        detail = await _consulta_case_detail(scraper, session, case, corte)
                    except ConsultaSessionExpired:
                        logger.error(
                            "sync_via_consulta: session expired again after reauth for case %s",
                            case.rol,
                        )
                        errors += 1
                        continue
                    except Exception as exc:
                        logger.error(
                            "sync_via_consulta: error on retry for case %s: %s",
                            case.rol, exc,
                        )
                        errors += 1
                        continue
                else:
                    logger.error(
                        "sync_via_consulta: ConsultaSessionExpired for case %s, "
                        "no reauth_callback provided",
                        case.rol,
                    )
                    errors += 1
                    continue

            if detail is None:
                logger.info(
                    "sync_via_consulta: case_id=%s rol=%s is reserved "
                    "(not found in consulta)",
                    case.id, case.rol,
                )
                if not dry_run:
                    case.consulta_reserved = True
                    db.commit()
                reserved += 1
                continue

            # Public case — persist via the existing movement + document pipeline.
            scraped_movements = convert_api_movements_to_scraped([
                {
                    "folio": m.folio,
                    "fecha": m.fecha,
                    "tipo_tramite": m.tipo_tramite,
                    "descripcion": m.descripcion,
                    "etapa": m.etapa,
                    "foja": m.foja,
                    "tiene_documento": m.tiene_documento,
                }
                for m in detail.movements
            ])

            if not dry_run:
                shared_budget = NotifyBudget.from_settings()
                stored_movements: list = []

                if scraped_movements:
                    new_count, alert_count = sync_svc.sync_movements(
                        case_id=int(case.id),
                        scraped_movements=scraped_movements,
                        budget=shared_budget,
                        notification_svc=notification_svc,
                        loaded=stored_movements,
                    )
                    created_movements += new_count
                    alerts_created += alert_count
                    logger.info(
                        "sync_via_consulta: %s → %d new movements, %d alerts",
                        case.rol, new_count, alert_count,
                    )

                escrito_rows = None
                stored_litigantes: list = []
                for entity_list, spec in [
                    (detail.litigantes, SPEC_LITIGANTE),
                    (detail.notificaciones, SPEC_NOTIFICACION),
                    (detail.escritos, SPEC_ESCRITO),
                    (detail.exhortos, SPEC_EXHORTO),
                ]:
                    synced = _sync_entities(
                        db, int(case.id), entity_list, spec,
                        case=case, lawyer=lawyer, webhooks=webhooks,
                        notification_svc=notification_svc, budget=shared_budget,
                        loaded=stored_litigantes if spec is SPEC_LITIGANTE else None,
                    )
                    if spec is SPEC_LITIGANTE:
                        clear_patrocinio_if_firm_litigante(db, case)
                    if spec is SPEC_ESCRITO:
                        escrito_rows = synced

                # Reconcile against this verified detail (S5), before the documents
                # and the recompute (sync_movements committed and expired the rows
                # it loaded; the reconciliation reloads them with one query).
                from app.services.reconciliacion_tribunal import reconciliar_caso

                reconciliar_caso(
                    db,
                    case,
                    detail,
                    movimientos=stored_movements if scraped_movements else None,
                    litigantes=stored_litigantes,
                )

                persisted_docs = DocumentPersistenceService().persist_from_detail(
                    detail, int(case.id), db, escrito_rows=escrito_rows
                )

                case.consulta_reserved = False
                # Only advance the detail-rotation cursor when the consulta actually
                # returned movements. A 0-movement consulta means the cuaderno is NOT
                # public (the movimientos are only visible via Mis Causas / the owner's
                # session). Leaving last_detail_checked_at untouched keeps the case at
                # the front of the detail-rotation queue (NULLS FIRST) so the owner-side
                # rotation brings the real movements — instead of being wrongly marked
                # "checked" with an empty cuaderno and stuck as 'indeterminate' forever.
                if detail.movements:
                    case.last_detail_checked_at = datetime.utcnow()
                # Shares this call's NotifyBudget (ADR-005) — see
                # detect_and_sync_movements for the same rationale.
                _maybe_recompute_deadlines(db, case, budget=shared_budget)
                _maybe_classify_matriz(db, case, mapping_cache=matriz_cache)
                db.commit()

                # Year floor: only recent cases' docs are downloaded (DOC_DOWNLOAD_MIN_YEAR).
                pending_docs = (
                    _docs_to_download(case.rol, persisted_docs)
                    if settings.DOC_DOWNLOAD_ENABLED and persisted_docs
                    else []
                )
                if pending_docs:
                    from app.services.document_downloader import (
                        DocumentDownloader,
                        AsyncSleepLimiter,
                    )
                    from app.services.storage_service import (
                        StorageService,
                        get_storage_backend,
                    )
                    storage_svc = StorageService(get_storage_backend(settings))
                    await DocumentDownloader().download_and_store(
                        pending_docs=pending_docs,
                        scraper=scraper,
                        pjud_session=session,
                        db=db,
                        storage_service=storage_svc,
                        limiter=AsyncSleepLimiter(delay=settings.DOCUMENT_INTER_DELAY),
                        enabled=True,
                    )
            else:
                logger.info(
                    "sync_via_consulta [dry_run]: case_id=%s rol=%s → %d movements "
                    "in detail (not persisted)",
                    case.id, case.rol, len(scraped_movements),
                )

        except Exception as exc:
            # Log the ORIGINAL error before the rollback: on a dead connection the
            # rollback can raise too and would hide the root cause.
            logger.error(
                "sync_via_consulta: failed for case_id=%s rol=%s: %s",
                case_id, case_rol, exc,
                exc_info=True,
            )
            db.rollback()
            errors += 1
            continue

    logger.info(
        "sync_via_consulta: done — %d new movements, %d alerts, %d reserved, %d errors",
        created_movements, alerts_created, reserved, errors,
    )
    # Send the batch's movement digests and release the SMTP connection.
    notification_svc.close()
    return created_movements, alerts_created, reserved, errors
