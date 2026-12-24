"""GET /cases/{case_id}/deadlines — procedural deadline timeline for a civil case.

Returns the case's ProceduralState, semáforo color, the full deadline timeline
(each row: type, label, legal_basis, due_date, triggered_at,
dias_habiles_remaining, status, source_movement_id), the próxima acción, and
advisory abandono / prescripción risk flags.

ALWAYS includes DEADLINE_DISCLAIMER — mandatory legal advisory notice.
Auth required; lawyer-scoped (404 when case not owned by caller).
"""

from __future__ import annotations

import logging
from datetime import date, datetime
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy import or_
from sqlalchemy.sql import nullslast

from app.api.deps import (
    ALL_CASES,
    get_current_lawyer,
    get_db,
    require_auditor,
    resolve_case_scope,
    apply_case_scope,
)
from app.core.deadlines_config import (
    DEADLINE_DISCLAIMER,
    DEADLINE_LABELS,
    PARALLEL_DEADLINE_VALUES,
    DeadlineType,
)
from app.core.decision_rules import RECOMMENDATION_DISCLAIMER, resolve_rule
from app.models.alert import Alert
from app.models.case import Case
from app.models.case_deadline import CaseDeadline
from app.models.case_litigante import CaseLitigante
from app.models.lawyer import Lawyer
from app.services.business_days import count_business_days_remaining, add_business_days
from app.services.deadline_engine import _today_chile, is_medida_prejudicial

from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

router = APIRouter()

_CHILE_TZ = ZoneInfo("America/Santiago")


def _resolve_deadline_alert_recipient_ids(db: Session, case: Case) -> list[int]:
    """Recipient lawyer ids for deadline_audit/deadline_added alerts (ADR-005).

    Resolves every abogado-of-record litigante on ``case`` via
    ``resolve_case_alert_recipients``; falls back to the case's existing
    owner lawyer (``case.lawyer_id``) when no internal recipient resolves
    yet (bootstrap window before litigantes are scraped, or only
    opposing/external counsel present) so the alert is never silently
    dropped. These are single auditor-initiated events — no NotifyBudget
    loop, unlike sync_movements's fan-out.
    """
    from app.services.lawyer_roster import resolve_case_alert_recipients

    recipients = resolve_case_alert_recipients(db, case)
    if recipients:
        return [r.id for r in recipients]
    # Business-purpose fallback (who gets notified) — follows the
    # asignación-por-nivel override, unlike sync/provenance lookups.
    fallback_lawyer = db.query(Lawyer).filter(Lawyer.id == case.effective_lawyer_id).first()
    return [fallback_lawyer.id] if fallback_lawyer else []

# ---------------------------------------------------------------------------
# Human-readable labels per deadline type (display copy, NOT legal text).
# Hoisted to deadlines_config.DEADLINE_LABELS so other consumers (e.g.
# calendar.py) resolve the exact same label — kept as a local alias here to
# avoid touching every call site in this module.
# ---------------------------------------------------------------------------

_DEADLINE_LABELS: dict[str, str] = DEADLINE_LABELS

_DEADLINE_ACTIONS: dict[str, str] = {
    "excepciones_8d": "Vence el plazo para que el ejecutado oponga excepciones (art. 459 CPC).",
    "traslado_ejecutante_4d": "Vence el traslado al ejecutante para responder a las excepciones (art. 466 CPC).",
    "termino_probatorio_10d": "Vence el término probatorio (art. 468 CPC).",
    "lista_testigos_2d": "Vence el plazo para presentar lista de testigos (art. 320 CPC, aplic. 469).",
    "reposicion_auto_prueba_3d": "Vence el plazo para reponer el auto de prueba (arts. 318-319 CPC).",
    "observaciones_prueba_6d": "Vence el plazo para hacer observaciones a la prueba (art. 469 CPC).",
    "sentencia_10d": "Vence el plazo para dictar sentencia definitiva (arts. 162/470 CPC).",
    "apelacion_5d": (
        "Vence el plazo para apelar de la sentencia; el ejecutado apela con "
        "solo efecto devolutivo, por lo que el apremio continúa (art. 475 CPC). "
        "El plazo para apelar la sentencia definitiva es de 10 días hábiles (art. 189 CPC)."
    ),
}


# ---------------------------------------------------------------------------
# Response schemas
# ---------------------------------------------------------------------------


class DeadlineItemResponse(BaseModel):
    """One procedural deadline in the timeline."""

    id: int
    deadline_type: str
    label: str
    legal_basis: str
    due_date: date
    triggered_at: date
    dias_habiles_remaining: int
    status: str
    is_manual: bool = False
    source_movement_id: Optional[int] = None
    # True only for a live acreditar-poder plazo that is provably the firm's own
    # (same rule the home panel uses). That plazo never colours the case's
    # semáforo, so a client can show it next to a green "Al día" without lying.
    firm_obligation: bool = False

    class Config:
        from_attributes = True


class ProximaAccionResponse(BaseModel):
    """The nearest active deadline + the action it represents."""

    deadline_type: str
    label: str
    due_date: date
    dias_habiles_remaining: int
    description: str


class RecommendedActionResponse(BaseModel):
    """The DecisionEngine's top-priority DEFENSE action for this case
    (req #5/#11) — resolved from ``Case.recommended_action_code`` against
    ``app.core.decision_rules.DECISION_RULES``. Always advisory."""

    code: str
    action_text: str
    legal_basis: str
    urgency: str
    disclaimer: str


class CaseDeadlinesResponse(BaseModel):
    """Full deadline response for a case."""

    case_id: int
    procedural_state: Optional[str]
    semaforo: Optional[str]
    active_deadlines: List[DeadlineItemResponse]
    proxima_accion: Optional[ProximaAccionResponse]
    recommended_action: Optional[RecommendedActionResponse]
    next_review_at: Optional[date]
    abandono_risk: str
    prescripcion_risk: str
    disclaimer: str


# ---------------------------------------------------------------------------
# Risk flag helpers
# ---------------------------------------------------------------------------

# Thresholds in days
_ABANDONO_APPROACHING_DAYS = 135   # ≈ 4.5 months
_ABANDONO_PRESUMIBLE_DAYS = 180    # ≈ 6 months (art. 152 CPC)
_ABANDONO_REBELDE_APPROACHING_DAYS = 912  # ≈ 2.5 years (art. 153 inc. 2 CPC)
_ABANDONO_REBELDE_PRESUMIBLE_DAYS = 1095  # ≈ 3 years

_PRESCRIPCION_APPROACHING_DAYS = 912   # ≈ 2.5 years (art. 2515 CC)
_PRESCRIPCION_AT_RISK_DAYS = 1095      # ≈ 3 years


def _compute_abandono_risk(case: Case) -> str:
    """Compute abandono_risk advisory flag from Case.last_movement_at.

    Art. 152 CPC: 6-month window (general).
    Art. 153 inc. 2 CPC: 3-year window for REBELDE cases.
    Returns: 'none' | 'approaching' | 'presumible'
    """
    if case.last_movement_at is None:
        return "none"

    today = datetime.now(_CHILE_TZ)
    elapsed_days = (today - _as_utc(case.last_movement_at)).days

    is_rebelde = (case.procedural_state or "").lower() == "rebelde"

    if is_rebelde:
        if elapsed_days >= _ABANDONO_REBELDE_PRESUMIBLE_DAYS:
            return "presumible"
        elif elapsed_days >= _ABANDONO_REBELDE_APPROACHING_DAYS:
            return "approaching"
        else:
            return "none"
    else:
        if elapsed_days >= _ABANDONO_PRESUMIBLE_DAYS:
            return "presumible"
        elif elapsed_days >= _ABANDONO_APPROACHING_DAYS:
            return "approaching"
        else:
            return "none"


def _compute_prescripcion_risk(case: Case) -> str:
    """Compute prescripcion_risk advisory flag from Case.filed_at.

    Art. 2515 CC: 3-year acción ejecutiva (pagaré: art. 98 Ley 18.092 = 1y,
    deferred to Slice B via Case.instrument_type).
    Returns: 'none' | 'approaching' | 'at_risk'
    """
    if case.filed_at is None:
        return "none"

    today = datetime.now(_CHILE_TZ)
    elapsed_days = (today - _as_utc(case.filed_at)).days

    if elapsed_days >= _PRESCRIPCION_AT_RISK_DAYS:
        return "at_risk"
    elif elapsed_days >= _PRESCRIPCION_APPROACHING_DAYS:
        return "approaching"
    else:
        return "none"


def _as_utc(dt: datetime) -> datetime:
    """Return an offset-aware datetime in Chile TZ from a naive or aware dt."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=_CHILE_TZ)
    return dt.astimezone(_CHILE_TZ)


# ---------------------------------------------------------------------------
# Auditor schemas
# ---------------------------------------------------------------------------


class CatalogItemResponse(BaseModel):
    value: str
    label: str
    dias: int
    legal_basis: str
    is_fatal: bool


class DeadlineStatusUpdateBody(BaseModel):
    status: str  # "cumplido" | "no_cumplido" | "active"


class DeadlineResponse(BaseModel):
    id: int
    case_id: int
    deadline_type: str
    legal_basis: Optional[str]
    due_date: date
    triggered_at: date
    status: str
    is_manual: bool
    marked_by: Optional[int] = None
    marked_at: Optional[datetime] = None
    source_movement_id: Optional[int] = None
    computed_at: Optional[datetime] = None
    created_at: Optional[datetime] = None

    class Config:
        from_attributes = True


class ManualDeadlineBody(BaseModel):
    deadline_type: str
    # The date the deadline starts running. due_date is derived =
    # start_date + the type's N días hábiles (CL holidays-aware).
    start_date: date


class AuditedDeadlineResponse(BaseModel):
    """One audited (cumplido / no_cumplido) deadline, enriched with case info."""

    id: int
    case_id: int
    rol: str
    caratula: str
    deadline_type: str
    label: str
    legal_basis: Optional[str]
    due_date: date
    triggered_at: date
    status: str
    is_manual: bool
    marked_at: Optional[datetime]
    abogado_nombre: Optional[str]


class DeadlineVerdictResponse(BaseModel):
    """One engine-computed verdict, enriched with case info.

    Kept apart from ``AuditedDeadlineResponse`` because the two are mutually
    exclusive by design: a row a human marked never receives a verdict, and a
    row the engine judged was never audited.
    """

    id: int
    case_id: int
    rol: str
    caratula: str
    deadline_type: str
    label: str
    legal_basis: Optional[str]
    due_date: date
    triggered_at: date
    verdict: str
    # The date PJUD PUBLISHED the filing, not the date it was filed.  The
    # screen needs it together with ``due_date`` to tell a delay that exceeds
    # the measurement error from one inside PJUD's ~4-day publication lag.
    verdict_acted_on: Optional[date]
    abogado_nombre: Optional[str]
    # Defendant RUTs, so the screen can be searched by RUT: the global case
    # search matches only rol/plaintiff/defendant, and the row shows no RUT.
    # A list because 89 causas have two defendants and 6 have three; keeping
    # only one would make the others unfindable.  Empty for the ~5% of causas
    # with no defendant on record.
    ruts: list[str]


# ---------------------------------------------------------------------------
# Auditor endpoints
# ---------------------------------------------------------------------------


@router.get("/deadlines/catalog", response_model=list[CatalogItemResponse])
async def get_deadlines_catalog(
    _current_lawyer: dict = Depends(get_current_lawyer),
):
    """Return the full DeadlineType catalog for the auditor manual-deadline modal."""
    return [
        CatalogItemResponse(
            value=dt.value,
            label=_DEADLINE_LABELS.get(dt.value, dt.value),
            dias=dt.dias_habiles,
            legal_basis=dt.legal_basis,
            is_fatal=dt.is_fatal,
        )
        for dt in DeadlineType
    ]


class ComputeDueResponse(BaseModel):
    deadline_type: str
    label: str
    legal_basis: str
    dias_habiles: int
    is_fatal: bool
    start_date: date
    due_date: date


@router.get("/deadlines/compute-due", response_model=ComputeDueResponse)
async def compute_due_date(
    deadline_type: str = Query(..., description="Catalog deadline type value"),
    start_date: date = Query(..., description="Date the deadline starts running"),
    _current_lawyer: dict = Depends(get_current_lawyer),
):
    """Preview a manual deadline's due_date = start_date + N días hábiles (CL holidays-aware)."""
    valid_values = {dt.value for dt in DeadlineType}
    if deadline_type not in valid_values:
        raise HTTPException(
            status_code=422,
            detail=f"deadline_type must be one of {sorted(valid_values)}",
        )
    dt = DeadlineType(deadline_type)
    return ComputeDueResponse(
        deadline_type=dt.value,
        label=_DEADLINE_LABELS.get(dt.value, dt.value),
        legal_basis=dt.legal_basis,
        dias_habiles=dt.dias_habiles,
        is_fatal=dt.is_fatal,
        start_date=start_date,
        due_date=add_business_days(start_date, dt.dias_habiles),
    )


@router.get("/deadlines/audited", response_model=list[AuditedDeadlineResponse])
async def list_audited_deadlines(
    status: Optional[str] = Query(
        default=None,
        description="Filter by audited status. Omitted → both cumplido and no_cumplido.",
    ),
    current_lawyer: dict = Depends(get_current_lawyer),
    db: Session = Depends(get_db),
):
    """List audited deadlines (cumplido / no_cumplido) for the caller's cases.

    Scoped via ``resolve_case_scope``: the auditor role sees the whole
    firm's caseload across ALL lawyers; every other role stays scoped to
    its own cases. Optional ``status`` narrows to a single audited status.
    """
    audited_statuses = {"cumplido", "no_cumplido"}
    if status is not None and status not in audited_statuses:
        raise HTTPException(
            status_code=422,
            detail=f"status must be one of {sorted(audited_statuses)}",
        )

    scope = resolve_case_scope(db, current_lawyer)
    status_filter = {status} if status is not None else audited_statuses

    rows_query = (
        db.query(CaseDeadline, Case)
        .join(Case, CaseDeadline.case_id == Case.id)
        .filter(
            CaseDeadline.status.in_(status_filter),
            # Parallel plazos get status "cumplido" from the ENGINE (detected
            # compliance, no marked_at): ~5.5k rows that are not audits and would
            # flood this list. A human-marked one (marked_at set) still shows.
            or_(
                CaseDeadline.deadline_type.notin_(PARALLEL_DEADLINE_VALUES),
                CaseDeadline.marked_at.isnot(None),
            ),
        )
    )
    rows = (
        apply_case_scope(rows_query, scope)
        .order_by(
            nullslast(CaseDeadline.marked_at.desc()),
            CaseDeadline.due_date.desc(),
        )
        .all()
    )

    # Resolve lawyer names once (small cache) for abogado_nombre.
    name_cache: dict[int, Optional[str]] = {}

    def _lawyer_name(lid: Optional[int]) -> Optional[str]:
        if lid is None:
            return None
        if lid not in name_cache:
            lw = db.get(Lawyer, lid)
            name_cache[lid] = lw.name if lw else None
        return name_cache[lid]

    return [
        AuditedDeadlineResponse(
            id=dl.id,
            case_id=case.id,
            rol=case.rol or "",
            caratula=f"{case.plaintiff or ''}/{case.defendant or ''}",
            deadline_type=dl.deadline_type,
            label=_DEADLINE_LABELS.get(dl.deadline_type, dl.deadline_type),
            legal_basis=dl.legal_basis,
            due_date=dl.due_date,
            triggered_at=dl.triggered_at,
            status=dl.status,
            is_manual=dl.is_manual,
            marked_at=dl.marked_at,
            abogado_nombre=_lawyer_name(case.effective_lawyer_id),
        )
        for dl, case in rows
    ]


class SemaforoReadingResponse(BaseModel):
    term_days: int
    due_date: date
    #: null once that reading's last day has gone by.
    level: Optional[str] = None


class EstadoPagoResponse(BaseModel):
    """Sysgal payment state of the case's client. Display only: it blocks nothing."""
    #: "moroso" | "pendiente" | "al_dia" | "sin_informacion"
    estado: str
    #: cuota_actual of the contract that decided the estado; null if unknown.
    cuota_actual: Optional[int] = None
    #: moroso on cuota 1 or 2: the poder acreditación would be held.
    bloquearia_poder: bool = False
    #: Date of Sysgal's daily cuotas copy; null for sin_informacion.
    copia_at: Optional[datetime] = None


class SemaforoPanelRowResponse(BaseModel):
    deadline_id: int
    case_id: int
    rol: str
    caratula: str
    tribunal: Optional[str] = None
    abogado_id: Optional[int] = None
    abogado_nombre: Optional[str] = None
    deadline_type: str
    label: str
    due_date: date
    #: Negative once expired.
    dias_habiles_remaining: int
    #: "verde" | "amarillo" | "rojo" from deadline_semaforo.assess; null in `vencidos`.
    level: Optional[str] = None
    #: false: several possible terms, none confirmed (see `readings`).
    term_confirmed: Optional[bool] = None
    #: Solo en ``vencidos``: no_cumplido = no se presento nada;
    #: fuera_de_plazo = SI se presento, tarde. Son cosas distintas.
    verdict: Optional[str] = None
    #: ``vencidos`` / ``fuera_de_plazo``: a human already marked the plazo (reviewed).
    #: Still listed; it no longer forces rojo nor escalates.
    revisado: bool = False
    readings: List[SemaforoReadingResponse] = []
    #: Every lawyer on the plazo (several when the same case is stored under
    #: more than one firm lawyer and was collapsed into this row).
    abogados: List[str] = []
    #: null when the case has no Sysgal causa at all.
    estado_pago: Optional[EstadoPagoResponse] = None


class SemaforoPanelResponse(BaseModel):
    today: date
    expired_window_days: int
    por_vencer: List[SemaforoPanelRowResponse]
    #: Fatal plazos with NO escrito filed (verdict no_cumplido): pending.
    vencidos: List[SemaforoPanelRowResponse]
    #: Escrito filed LATE (verdict fuera_de_plazo): history, never pending.
    fuera_de_plazo: List[SemaforoPanelRowResponse] = []


@router.get("/deadlines/semaforo", response_model=SemaforoPanelResponse)
async def get_semaforo_panel(
    current_lawyer: dict = Depends(get_current_lawyer),
    db: Session = Depends(get_db),
):
    """Fatal plazos for the home-screen panel. Read-only.

    ``por_vencer``: live plazos with the level from ``deadline_semaforo.assess``
    (most urgent first). ``vencidos``: expired with no escrito filed, and
    ``fuera_de_plazo``: filed late (history), both from ``plazos_vencidos``
    inside ``VENCIDOS_WINDOW_DAYS`` (the single S1 rule the admin tarjeta
    shares). Plazos that are the counterparty's are never returned. Scoped via
    ``resolve_case_scope``: admin/auditor see the firm, every other role its
    own cases.
    """
    from dataclasses import asdict

    from app.services.plazos_vencidos import VENCIDOS_WINDOW_DAYS
    from app.services.semaforo_panel import build_panel

    scope = resolve_case_scope(db, current_lawyer)
    today = _today_chile()
    panel = build_panel(db, today, None if scope is ALL_CASES else scope)
    return SemaforoPanelResponse(
        today=today,
        expired_window_days=VENCIDOS_WINDOW_DAYS,
        por_vencer=[SemaforoPanelRowResponse(**asdict(r)) for r in panel.por_vencer],
        vencidos=[SemaforoPanelRowResponse(**asdict(r)) for r in panel.vencidos],
        fuera_de_plazo=[SemaforoPanelRowResponse(**asdict(r)) for r in panel.fuera_de_plazo],
    )


@router.get("/deadlines/verdicts", response_model=list[DeadlineVerdictResponse])
async def list_deadline_verdicts(
    current_lawyer: dict = Depends(get_current_lawyer),
    db: Session = Depends(get_db),
):
    """List engine-computed deadline verdicts for the caller's cases.

    Scoped via ``resolve_case_scope`` exactly like the audited list: the
    auditor and admin roles see the whole firm, every other role sees its own
    cases.

    Filtering on ``verdict IS NOT NULL`` is what keeps human audits out: the
    engine refuses to judge a row a human already marked, so an audited row
    can never appear here.
    """
    scope = resolve_case_scope(db, current_lawyer)

    rows_query = db.query(CaseDeadline, Case).join(
        Case, CaseDeadline.case_id == Case.id
    ).filter(CaseDeadline.verdict.isnot(None))

    rows = (
        apply_case_scope(rows_query, scope)
        .order_by(
            nullslast(CaseDeadline.verdict_acted_on.desc()),
            CaseDeadline.due_date.desc(),
        )
        .all()
    )

    # Defendant RUTs for every case in one query, same reasoning as the names
    # below: a per-case lookup over ~1.6k rows would be unusable.
    case_ids = {case.id for _, case in rows}
    ruts_by_case: dict[int, list[str]] = {}
    if case_ids:
        rut_rows = (
            db.query(CaseLitigante.case_id, CaseLitigante.rut)
            .filter(
                CaseLitigante.case_id.in_(case_ids),
                CaseLitigante.participante == "DDO.",
                CaseLitigante.rut.isnot(None),
                CaseLitigante.rut != "",
            )
            .distinct()
            .all()
        )
        for cid, rut in rut_rows:
            ruts_by_case.setdefault(cid, []).append(rut)

    # One query for every name rather than one per lawyer: this list is
    # firm-wide for admin/auditor, so the per-id lookup the audited endpoint
    # uses would be ~24 round trips through the Cloud SQL proxy.
    lawyer_ids = {case.effective_lawyer_id for _, case in rows} - {None}
    names: dict[int, str] = (
        dict(db.query(Lawyer.id, Lawyer.name).filter(Lawyer.id.in_(lawyer_ids)).all())
        if lawyer_ids
        else {}
    )

    return [
        DeadlineVerdictResponse(
            id=dl.id,
            case_id=case.id,
            rol=case.rol or "",
            caratula=f"{case.plaintiff or ''}/{case.defendant or ''}",
            deadline_type=dl.deadline_type,
            label=_DEADLINE_LABELS.get(dl.deadline_type, dl.deadline_type),
            legal_basis=dl.legal_basis,
            due_date=dl.due_date,
            triggered_at=dl.triggered_at,
            verdict=dl.verdict,
            verdict_acted_on=dl.verdict_acted_on,
            abogado_nombre=names.get(case.effective_lawyer_id),
            ruts=sorted(ruts_by_case.get(case.id, [])),
        )
        for dl, case in rows
    ]


@router.put("/{case_id}/deadlines/{deadline_id}/status", response_model=DeadlineResponse)
async def update_deadline_status(
    case_id: int,
    deadline_id: int,
    body: DeadlineStatusUpdateBody,
    auditor_rut: str = Depends(require_auditor),
    db: Session = Depends(get_db),
):
    """Mark a deadline as cumplido / no_cumplido / active (auditor or admin only).

    A human decision stops the plazo's redness and its escalation. A lost fatal
    plazo marked ``no_cumplido`` stays listed as a vencido with ``revisado=true``
    (semáforo ``vencidos`` and the tarjeta); any other result takes it off the list.
    """
    allowed_statuses = {"cumplido", "no_cumplido", "active"}
    if body.status not in allowed_statuses:
        raise HTTPException(status_code=422, detail=f"status must be one of {allowed_statuses}")

    deadline = (
        db.query(CaseDeadline)
        .filter(
            CaseDeadline.id == deadline_id,
            CaseDeadline.case_id == case_id,
        )
        .first()
    )
    if not deadline:
        raise HTTPException(status_code=404, detail="Deadline not found")

    case = db.query(Case).filter(Case.id == case_id).first()
    if not case:
        raise HTTPException(status_code=404, detail="Case not found")

    # Resolve auditor's lawyer id from the RUT returned by require_auditor
    from app.models.lawyer import Lawyer

    auditor = db.query(Lawyer).filter(Lawyer.rut == auditor_rut).first()
    auditor_id = auditor.id if auditor else None

    deadline.status = body.status
    deadline.marked_by = auditor_id
    deadline.marked_at = datetime.utcnow()

    # Notify every abogado-of-record litigante on the case (ADR-005), not
    # just case.lawyer_id — falls back to the case's owner lawyer when no
    # internal recipient resolves yet (bootstrap window) so the alert is
    # never silently dropped.
    for recipient_id in _resolve_deadline_alert_recipient_ids(db, case):
        alert = Alert(
            lawyer_id=recipient_id,
            case_id=case.id,
            type="deadline_audit",
            title=f"Plazo {body.status} · {case.rol}",
            message=f"El auditor marcó '{deadline.deadline_type}' como {body.status}.",
            created_at=datetime.utcnow(),
        )
        db.add(alert)
    # A human decision on a lost fatal plazo stops it reddening the case and being
    # escalated (Fase 0): the engine reads marked_by/marked_at, so refresh the semáforo
    # now instead of waiting for the next sync. A ``no_cumplido`` mark keeps the plazo
    # on the vencidos list (and ``plazo_fatal_incumplido``), flagged ``revisado``; any
    # other result takes it off the list. Best-effort: the mark itself must never fail
    # because of it.
    if body.status in ("no_cumplido", "cumplido"):
        try:
            from app.services.deadline_engine import DeadlineEngine

            with db.begin_nested():
                DeadlineEngine.recompute_case(db, case)
        except Exception:  # pragma: no cover - defensive boundary
            logger.exception("recompute_case failed after marking deadline %s", deadline.id)
    db.commit()
    db.refresh(deadline)
    return deadline


@router.post("/{case_id}/deadlines", response_model=DeadlineResponse, status_code=201)
async def create_manual_deadline(
    case_id: int,
    body: ManualDeadlineBody,
    auditor_rut: str = Depends(require_auditor),
    db: Session = Depends(get_db),
):
    """Add a manual deadline to a case from the catalog (auditor or admin only)."""
    # Validate deadline_type is a known catalog value
    valid_values = {dt.value for dt in DeadlineType}
    if body.deadline_type not in valid_values:
        raise HTTPException(
            status_code=422,
            detail=f"deadline_type must be one of {sorted(valid_values)}",
        )

    case = db.query(Case).filter(Case.id == case_id).first()
    if not case:
        raise HTTPException(status_code=404, detail="Case not found")

    dt = DeadlineType(body.deadline_type)
    # The deadline runs from start_date; due_date = start_date + N días hábiles
    # (CL holidays-aware) — same arithmetic the engine uses for automatic deadlines.
    triggered_at = body.start_date
    due_date = add_business_days(triggered_at, dt.dias_habiles)

    new_deadline = CaseDeadline(
        case_id=case_id,
        deadline_type=dt.value,
        legal_basis=dt.legal_basis,
        due_date=due_date,
        triggered_at=triggered_at,
        status="active",
        is_manual=True,
        computed_at=None,
    )
    db.add(new_deadline)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        # Unique constraint clash: (case_id, deadline_type, triggered_at=today).
        # Strategy: return 409 — auditor must pick a different type or wait until tomorrow.
        raise HTTPException(
            status_code=409,
            detail=(
                f"A deadline of type '{dt.value}' starting on {triggered_at} already exists for this case. "
                "Change the deadline_type or the start date."
            ),
        )

    # Notify every abogado-of-record litigante on the case (ADR-005), not
    # just case.lawyer_id — same fallback semantics as deadline_audit above.
    for recipient_id in _resolve_deadline_alert_recipient_ids(db, case):
        alert = Alert(
            lawyer_id=recipient_id,
            case_id=case.id,
            type="deadline_added",
            title=f"Nuevo plazo · {case.rol}",
            message=f"El auditor agregó un plazo manual '{dt.value}' con vencimiento {due_date}.",
            created_at=datetime.utcnow(),
        )
        db.add(alert)
    db.commit()
    db.refresh(new_deadline)
    return new_deadline


# ---------------------------------------------------------------------------
# Endpoint
# ---------------------------------------------------------------------------


@router.get("/{case_id}/deadlines", response_model=CaseDeadlinesResponse)
async def get_case_deadlines(
    case_id: int,
    current_lawyer: dict = Depends(get_current_lawyer),
    db: Session = Depends(get_db),
):
    """Return the procedural deadline timeline for a case.

    Auth required. Case must be visible to the caller: owned by the
    requesting lawyer, or any study case for the auditor role (404
    otherwise). The response always includes a mandatory legal disclaimer.
    """
    scope = resolve_case_scope(db, current_lawyer)

    case = apply_case_scope(
        db.query(Case).filter(Case.id == case_id), scope
    ).first()

    if not case:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Case not found",
        )

    today = datetime.now(_CHILE_TZ).date()

    # Fetch active deadline rows ordered by due_date ASC
    # A medida prejudicial carries no plazos: stale rows must not leak.
    deadline_rows: list[CaseDeadline] = (
        []
        if is_medida_prejudicial(case.procedure)
        else db.query(CaseDeadline)
        .filter(
            CaseDeadline.case_id == case_id,
            # active + audited (cumplido/no_cumplido) so the lawyer SEES audited
            # deadlines; only "superseded" rows are hidden.
            CaseDeadline.status != "superseded",
        )
        .order_by(CaseDeadline.due_date.asc())
        .all()
    )

    def _is_firm_obligation(row: CaseDeadline) -> bool:
        if row.deadline_type != DeadlineType.ACREDITAR_PODER_3D.value or row.status != "active":
            return False
        from app.services.sync_service import poder_obligation_is_ours

        return poder_obligation_is_ours(db, case, row, today) is not None

    active_deadlines: list[DeadlineItemResponse] = [
        DeadlineItemResponse(
            id=row.id,
            deadline_type=row.deadline_type,
            label=_DEADLINE_LABELS.get(row.deadline_type, row.deadline_type),
            legal_basis=row.legal_basis or "",
            due_date=row.due_date,
            triggered_at=row.triggered_at,
            dias_habiles_remaining=count_business_days_remaining(row.due_date, today),
            status=row.status,
            is_manual=row.is_manual,
            source_movement_id=row.source_movement_id,
            firm_obligation=_is_firm_obligation(row),
        )
        for row in deadline_rows
    ]

    # Próxima acción = nearest active deadline (first in the ASC-ordered list),
    # EXCLUDING the parallel ones. A parallel deadline is shown in the timeline
    # above but never recommended as the next action: the movement that starts it
    # does not say WHICH party it is addressed to (the "Previo a proveer" can
    # target either side's lawyer), and "próxima acción" tells the reader what to
    # DO — same reason these types emit no alert. Drop the filter once the
    # addressee is known and the obligation can be attributed to the firm.
    proxima_accion: Optional[ProximaAccionResponse] = None
    accionables = [
        d for d in active_deadlines
        if d.deadline_type not in PARALLEL_DEADLINE_VALUES
    ]
    if accionables:
        nearest = accionables[0]
        proxima_accion = ProximaAccionResponse(
            deadline_type=nearest.deadline_type,
            label=nearest.label,
            due_date=nearest.due_date,
            dias_habiles_remaining=nearest.dias_habiles_remaining,
            description=_DEADLINE_ACTIONS.get(
                nearest.deadline_type,
                f"Vence plazo {nearest.label}.",
            ),
        )

    # Recommended action (req #5/#11) — resolve the denormalized code
    # DecisionEngine wrote onto the case (via DeadlineEngine.recompute_case)
    # into real display text. A stale/unrecognised code resolves to None
    # rather than erroring the endpoint.
    recommended_action: Optional[RecommendedActionResponse] = None
    rule = resolve_rule(getattr(case, "recommended_action_code", None))
    if rule is not None:
        recommended_action = RecommendedActionResponse(
            code=rule.code,
            action_text=rule.action_text,
            legal_basis=rule.legal_basis,
            urgency=rule.urgency.value,
            disclaimer=RECOMMENDATION_DISCLAIMER,
        )

    return CaseDeadlinesResponse(
        case_id=case.id,
        procedural_state=case.procedural_state,
        semaforo=case.semaforo,
        active_deadlines=active_deadlines,
        proxima_accion=proxima_accion,
        recommended_action=recommended_action,
        next_review_at=getattr(case, "next_review_at", None),
        abandono_risk=_compute_abandono_risk(case),
        prescripcion_risk=_compute_prescripcion_risk(case),
        disclaimer=DEADLINE_DISCLAIMER,
    )
