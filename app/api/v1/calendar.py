"""Calendar endpoint — slice 2a/2b of req #5/#11 (calendarización).

Agenda of upcoming/overdue DEADLINES across the caller's scoped cases, sorted
by date ascending, plus the standing OPPORTUNITIES returned apart and undated.
Reuses data already denormalized on ``Case`` at the end of every sync
(``DeadlineEngine.recompute_case`` / ``DecisionEngine``):
``next_deadline_at``/``next_deadline_fatal`` and
``next_review_at``/``recommended_action_code``. This endpoint performs no
new computation — it is a read-only fan-out + windowing view over columns
the engine already writes. Deadline items additionally resolve a real
``label`` by looking up the backing ``CaseDeadline`` row (same resolution
``GET /cases/{id}/deadlines`` already performs via ``DEADLINE_LABELS``).
"""

from datetime import date, timedelta
from typing import List, Literal, Optional

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict
from sqlalchemy import or_
from sqlalchemy.orm import Session, joinedload

from app.api.deps import (
    get_db,
    get_current_lawyer,
    resolve_case_scope,
    apply_case_scope,
)
from app.core.decision_rules import resolve_rule
from app.core.deadlines_config import DEADLINE_LABELS, PARALLEL_DEADLINE_VALUES
from app.models.case import Case
from app.models.case_deadline import CaseDeadline
from app.models.lawyer import Lawyer
from app.services.deadline_engine import _today_chile

router = APIRouter()


# ---------------------------------------------------------------------------
# Response schemas
# ---------------------------------------------------------------------------


class CalendarItemResponse(BaseModel):
    """One dated agenda entry: a procedural deadline.

    ``kind`` is kept (today it only ever takes ``"deadline"``) so existing
    consumers that branch on it keep working; undated opportunities no longer
    travel here, see ``OpportunityResponse``."""

    date: date
    kind: Literal["deadline"]
    case_id: int
    rol: str
    caratulado: str
    court_name: Optional[str] = None
    semaforo: Optional[str] = None
    # S5 single colour source: the case's stored ``Case.semaforo`` (the engine's
    # colour, with the fatal plazo winning over liberación / patrocinio). Clients
    # paint the plazo with THIS, never with a colour derived from its dates.
    case_semaforo: Optional[str] = None
    fatal: Optional[bool] = None
    label: Optional[str] = None
    # Machine-readable plazo type (``DeadlineType.value``), so a client can decide
    # what to count without matching on the human ``label``. None when no active
    # row backs the case's next_deadline_at.
    deadline_type: Optional[str] = None
    overdue: bool

    model_config = ConfigDict(from_attributes=True)


class OpportunityResponse(BaseModel):
    """A standing opportunity (abandono / prescripción / apremio) on a case.

    Deliberately has NO date and NO ``overdue``: these have no legal date. The
    ``next_review_at`` the DecisionEngine stores for them is derived from the
    case id only to spread review load across days, so exposing it would show
    an invented date beside real plazos (and let it later read as "overdue")."""

    case_id: int
    rol: str
    caratulado: str
    court_name: Optional[str] = None
    semaforo: Optional[str] = None
    recommended_action: Optional[str] = None
    urgency: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)


class CalendarSummaryResponse(BaseModel):
    """``total``/``overdue_count``/``fatal_count`` count dated ``items`` only;
    opportunities and lost fatal plazos (``incumplido_count``) have their own
    counters so they never inflate the KPIs."""

    total: int
    overdue_count: int
    fatal_count: int
    opportunities_count: int
    incumplido_count: int = 0

    model_config = ConfigDict(from_attributes=True)


class CalendarResponse(BaseModel):
    items: List[CalendarItemResponse]
    summary: CalendarSummaryResponse
    opportunities: List[OpportunityResponse]

    model_config = ConfigDict(from_attributes=True)


# ---------------------------------------------------------------------------
# Windowing rules
# ---------------------------------------------------------------------------


def _is_still_active(case: Case) -> bool:
    """Whether an overdue item on this case should still count as
    actionable. Simple rule: semaforo not in {verde, gris} — those two
    mean nothing urgent is pending (cleared / not applicable)."""
    return case.semaforo not in ("verde", "gris")


def _resolve_window(
    item_date: date,
    today: date,
    horizon_end: date,
    include_overdue: bool,
    case: Case,
) -> tuple[bool, bool]:
    """Return ``(include, overdue)`` for a single candidate date against the
    ``[today, horizon_end]`` window.

    - Inside the window (inclusive both ends): always included, not overdue.
    - Before ``today`` (past-due): included only when ``include_overdue`` is
      true AND the case is still active (``_is_still_active``); overdue=True.
    - Beyond ``horizon_end``: excluded.
    """
    if today <= item_date <= horizon_end:
        return True, False
    if item_date < today:
        if include_overdue and _is_still_active(case):
            return True, True
    return False, False


# Explicit display order for opportunities. ``Urgency`` is a plain str Enum, so
# sorting on its value would be alphabetical (alta < baja < critica < media),
# which is wrong; relying on declaration order would silently break if someone
# reorders the enum. Most urgent first. Unknown/missing urgency sorts last.
_URGENCY_RANK = {"critica": 0, "alta": 1, "media": 2, "baja": 3}
_UNKNOWN_URGENCY_RANK = len(_URGENCY_RANK)


def _opportunity_sort_key(opp: OpportunityResponse) -> tuple:
    # Never the synthetic review date: it is a load-spreading artifact and
    # would make the order depend on the case id.
    return (_URGENCY_RANK.get(opp.urgency, _UNKNOWN_URGENCY_RANK), opp.rol, opp.case_id)


def _caratulado(case: Case) -> str:
    return f"{case.plaintiff or ''}/{case.defendant or ''}"


def _label_of(deadline_type: Optional[str]) -> Optional[str]:
    return None if deadline_type is None else DEADLINE_LABELS.get(deadline_type, deadline_type)


def _deadline_labels_by_case(db: Session, cases: List[Case]) -> dict:
    """Map ``{case_id: label}`` for the cases' next active deadline, in ONE query.

    Same resolution ``GET /cases/{id}/deadlines`` performs: the CaseDeadline row's
    ``deadline_type`` mapped through the shared ``DEADLINE_LABELS`` catalog. A view
    over ``_deadline_types_by_case`` (one query, never one per case: the sidebar
    calls this endpoint on every page load).
    """
    return {
        case_id: DEADLINE_LABELS.get(dtype, dtype)
        for case_id, dtype in _deadline_types_by_case(db, cases).items()
    }


def _deadline_types_by_case(db: Session, cases: List[Case]) -> dict:
    """Map ``{case_id: deadline_type}`` for the cases' next active deadline, in ONE query.

    Reuses the SAME resolution ``GET /cases/{id}/deadlines`` already performs
    (look up the CaseDeadline row and map its ``deadline_type`` through the
    shared ``DEADLINE_LABELS`` catalog) instead of reinventing it here — this
    endpoint stays a read-only fan-out over engine-computed state.

    A case with no matching active row is simply absent from the map, so the
    caller reads None (e.g. a case whose ``next_deadline_at`` was set without a
    backing CaseDeadline row — should not happen via the real engine pipeline,
    but kept safe for callers that write the denormalized column directly,
    such as tests/fixtures).

    Batched on purpose: the sidebar calls this endpoint on every page load, and
    resolving the label per case cost one round trip over the Cloud SQL proxy
    for each case carrying a deadline.
    """
    wanted = {c.id: c.next_deadline_at for c in cases if c.next_deadline_at is not None}
    if not wanted:
        return {}

    rows = (
        db.query(CaseDeadline)
        .filter(
            CaseDeadline.case_id.in_(list(wanted)),
            CaseDeadline.status == "active",
            # next_deadline_at only ever comes from an ACTIONABLE plazo; a parallel
            # (display-only) row sharing its due_date must not lend its label.
            CaseDeadline.deadline_type.notin_(PARALLEL_DEADLINE_VALUES),
        )
        .order_by(CaseDeadline.id.asc())
        .all()
    )

    types: dict = {}
    for row in rows:
        # Same predicate the per-case query applied: the row must match the
        # case's own next_deadline_at, and the LOWEST id wins.
        if row.due_date != wanted.get(row.case_id) or row.case_id in types:
            continue
        types[row.case_id] = row.deadline_type
    return types


@router.get("", response_model=CalendarResponse)
async def get_calendar(
    days: int = Query(30, ge=1, description="Horizon in days from today (inclusive)"),
    include_overdue: bool = Query(
        True, description="Also include past-due items that are still active"
    ),
    abogado_rut: Optional[str] = Query(
        None,
        description=(
            "Narrow the calendar to cases where this RUT is a firm-side abogado. "
            "Lets an auditor/admin see one lawyer's personal agenda; mirrors /cases."
        ),
    ),
    db: Session = Depends(get_db),
    current_lawyer: dict = Depends(get_current_lawyer),
):
    """Agenda of upcoming/overdue deadlines, plus undated opportunities.

    Scoped like the stats endpoints: a regular lawyer sees only cases where
    they are an abogado-of-record litigante; auditor/admin see every study
    case (``resolve_case_scope`` / ``apply_case_scope``). Archived cases are
    excluded.

    ``items`` holds only real dated plazos: a ``deadline`` item when
    ``next_deadline_at`` falls in the window.

    ``opportunities`` holds every in-scope case that has a standing
    opportunity, i.e. a ``next_review_at`` that does not merely mirror the
    plazo (the engine mirrors it when a plazo exists, and that date is already
    in ``items``). With no plazo, a ``next_review_at`` is only ever set by the
    engine for abandono / prescripción / apremio. They carry no date, so the
    window (``days``/``include_overdue``) and ``_is_still_active`` do not apply:
    those filters judged whether a dated item was stale, and there is no date
    to judge. Whether an opportunity exists is the engine's call, not the
    calendar's. Order: rule urgency (most urgent first), then ``rol``.
    ``recommended_action``/``urgency`` come from ``Case.recommended_action_code``
    via ``app.core.decision_rules.resolve_rule`` (same resolution the
    ``/cases/{id}/deadlines`` endpoint uses).
    """
    scope = resolve_case_scope(db, current_lawyer)
    # Only cases that can actually produce an item. A causa with neither date
    # contributes nothing to the response, so hydrating it is pure waste: on the
    # real portfolio that is 11.959 of 14.645 rows discarded in Python, on an
    # endpoint the sidebar calls on every page load. The horizon is NOT filtered
    # here — an overdue item may be arbitrarily old — and it would buy almost
    # nothing anyway (2.686 -> 2.622 rows at 30 days).
    query = (
        db.query(Case)
        .options(joinedload(Case.court))
        .filter(
            Case.status != "archived",
            # A lost fatal plazo has no dates but must still be counted.
            or_(
                Case.next_deadline_at.isnot(None),
                Case.next_review_at.isnot(None),
                Case.plazo_fatal_incumplido.is_(True),
            ),
        )
    )
    query = apply_case_scope(query, scope)

    # Optional per-abogado narrowing (mirrors /cases): an auditor/admin can pull
    # one lawyer's personal agenda by passing that lawyer's RUT. Intersect the
    # scoped set with the cases where abogado_rut is an abogado-of-record.
    if abogado_rut:
        from app.api.deps import _resolve_lawyer_id
        from app.services.lawyer_roster import case_ids_for_abogado

        account_lawyer = db.get(Lawyer, _resolve_lawyer_id(db, current_lawyer))
        if account_lawyer:
            allowed_ids = case_ids_for_abogado(db, account_lawyer.rut, abogado_rut)
            query = query.filter(Case.id.in_(list(allowed_ids)))

    cases = query.all()
    deadline_types = _deadline_types_by_case(db, cases)

    today = _today_chile()
    horizon_end = today + timedelta(days=days)

    items: List[CalendarItemResponse] = []
    opportunities: List[OpportunityResponse] = []
    for case in cases:
        court_name = case.court.name if case.court else None
        caratulado = _caratulado(case)

        if case.next_deadline_at is not None:
            include, overdue = _resolve_window(
                case.next_deadline_at, today, horizon_end, include_overdue, case
            )
            if include:
                items.append(
                    CalendarItemResponse(
                        date=case.next_deadline_at,
                        kind="deadline",
                        case_id=case.id,
                        rol=case.rol,
                        caratulado=caratulado,
                        court_name=court_name,
                        semaforo=case.semaforo,
                        case_semaforo=case.semaforo,
                        fatal=bool(case.next_deadline_fatal),
                        label=_label_of(deadline_types.get(case.id)),
                        deadline_type=deadline_types.get(case.id),
                        overdue=overdue,
                    )
                )

        # DecisionEngine mirrors the plazo into next_review_at when a case has one,
        # so that date is already an item above. Only a review with no plazo
        # behind it is a standing opportunity.
        review_mirrors_deadline = (
            case.next_deadline_at is not None
            and case.next_review_at == case.next_deadline_at
        )
        if case.next_review_at is not None and not review_mirrors_deadline:
            rule = resolve_rule(case.recommended_action_code)
            opportunities.append(
                OpportunityResponse(
                    case_id=case.id,
                    rol=case.rol,
                    caratulado=caratulado,
                    court_name=court_name,
                    semaforo=case.semaforo,
                    recommended_action=rule.action_text if rule else None,
                    urgency=rule.urgency.value if rule else None,
                )
            )

    items.sort(key=lambda i: (i.date, i.case_id, i.kind))
    opportunities.sort(key=_opportunity_sort_key)

    summary = CalendarSummaryResponse(
        total=len(items),
        overdue_count=sum(1 for i in items if i.overdue),
        fatal_count=sum(1 for i in items if i.fatal),
        opportunities_count=len(opportunities),
        incumplido_count=sum(1 for c in cases if c.plazo_fatal_incumplido),
    )

    return CalendarResponse(items=items, summary=summary, opportunities=opportunities)
