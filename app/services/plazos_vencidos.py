"""ONE rule and ONE list of vencidos for every screen (S1). Read-only.

A *vencido* is a fatal plazo whose escrito was NEVER filed:

* verdict ``no_cumplido`` (the engine's evidence; the row ``status`` is NOT the
  rule: the real "sin presentar" rows keep status active / expired /
  superseded, while status ``no_cumplido`` also marks plazos filed LATE);
* not resolved by a human: a row an auditor marked with any result other than
  ``no_cumplido`` (cumplido, active...) is out. A human ``no_cumplido`` mark
  confirms nothing was filed, so the row stays, flagged ``revisado`` (L7: it
  keeps ``Case.plazo_fatal_incumplido`` but no longer forces rojo, the motivo
  or the escalation, see ``needs_attention``);
* due within the last ``VENCIDOS_WINDOW_DAYS`` (60, the Fase 0 window that
  reddens a case);
* one of ``VENCIDO_TYPES``: ``excepciones_8d`` and ``acreditar_poder_3d``
  (Marcelo 23/12: the poder is fatal too). The appeal is a right, never a
  vencido;
* the firm's own (``is_firm_plazo``), on an active, non-terminated,
  non-medida-prejudicial case;
* counted once: a ``superseded`` row whose plazo has a newer open row
  (``active`` / ``expired``, same case and type) is represented by that row,
  and the same case stored under several lawyers collapses like the semáforo.

``fuera_de_plazo`` (an escrito WAS filed, late) is history, never pending: same
filters, its own list.

The row-level rule (``is_vencido_row``), the successor rule
(``has_open_successor``) and ownership (``is_firm_plazo``) are shared, query-free
predicates: ``case_vencidos`` applies them to ONE case's rows, which is how the
engine derives ``Case.plazo_fatal_incumplido``, the forced-rojo motivo and the
Fase 0 escalation (``escalamiento_plazos.is_unreviewed_fatal_vencido``) without
running this service per case.

Consumers of the list: the home semáforo (``semaforo_panel``) and the admin
tarjeta (``GET /cases/plazos-vencidos-sin-escrito``). The one-time e-mail /
in-app ``plazo_vencido`` notice keeps its own selector and 30-day window
(``semaforo_alerts.expired_unfiled_deadlines``): it is a notification sent
once, not this list.

This module imports nothing from the engine at load time:
``escalamiento_plazos`` (imported by the engine) depends on it.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from app.core.deadlines_config import (
    FATAL_DEADLINE_VALUES,
    OPTIONAL_ACTIONABLE_VALUES,
    DeadlineType,
)
from app.models.case import Case
from app.models.case_deadline import CaseDeadline
from app.models.movement import Movement
from app.services.deadline_verdict import Verdict
from app.services.poder_deadline import obligation_is_ours

if TYPE_CHECKING:
    from app.services.semaforo_panel import PanelRow

#: The single vencidos window; also the Fase 0 window that reddens a case.
VENCIDOS_WINDOW_DAYS = 60

#: Fatal plazos whose lapse is a loss. The appeal (optional) is a right.
VENCIDO_TYPES: frozenset[str] = FATAL_DEADLINE_VALUES - OPTIONAL_ACTIONABLE_VALUES

_PODER = DeadlineType.ACREDITAR_PODER_3D.value
_NO_CUMPLIDO = Verdict.NO_CUMPLIDO.value
_FUERA_DE_PLAZO = Verdict.FUERA_DE_PLAZO.value
#: Rows that stand for the plazo now; a superseded row behind one is not counted.
_OPEN_STATUSES = ("active", "expired")

Movements = list | Callable[[], list]


@dataclass
class PlazosVencidos:
    #: Never filed: pending. Newest first.
    vencidos: list[PanelRow]
    #: Filed late: history. Newest first.
    fuera_de_plazo: list[PanelRow]


# ---------------------------------------------------------------------------
# The rule, as query-free predicates (shared with the engine)
# ---------------------------------------------------------------------------


def human_marked(row: Any) -> bool:
    """A human (auditor / admin) marked the row, whatever the result."""
    return row.marked_by is not None or row.marked_at is not None


def human_resolved(row: Any) -> bool:
    """A human mark with any result other than ``no_cumplido``."""
    return human_marked(row) and row.status != _NO_CUMPLIDO


def _in_rule(row: Any, today: date) -> bool:
    return (
        row.deadline_type in VENCIDO_TYPES
        and today - timedelta(days=VENCIDOS_WINDOW_DAYS) <= row.due_date < today
        and not human_resolved(row)
    )


def is_vencido_row(row: Any, today: date) -> bool:
    """The row-level S1 rule: never filed, in the window, not resolved by a human."""
    return row.verdict == _NO_CUMPLIDO and _in_rule(row, today)


def needs_attention(row: Any, today: date) -> bool:
    """A vencido nobody has reviewed: the colour / motivo / escalation rule (L7).

    A human ``no_cumplido`` mark keeps the row on the list and the compliance
    flag (``is_vencido_row``), but any human mark means "reviewed": it no longer
    forces rojo, sets the motivo or escalates.
    """
    return is_vencido_row(row, today) and not human_marked(row)


def is_late_filed_row(row: Any, today: date) -> bool:
    """Same filters, escrito filed late: history."""
    return row.verdict == _FUERA_DE_PLAZO and _in_rule(row, today)


def has_open_successor(row: Any, case_rows: Iterable[Any]) -> bool:
    """A ``superseded`` row whose plazo has a newer open row (same case and type)."""
    if row.status != "superseded":
        return False
    return any(
        o.id is not None and row.id is not None and o.id > row.id
        and o.case_id == row.case_id
        and o.deadline_type == row.deadline_type
        and o.status in _OPEN_STATUSES
        for o in case_rows
    )


def is_firm_plazo(row: Any, side: str, movements: Movements) -> bool:
    """Is this plazo the firm's own obligation?

    Excepciones: unless the firm is the demandante. Poder: the movement that
    opened it answers our excepciones filing (``poder_deadline.obligation_is_ours``,
    no due-date check, so it also judges a lapsed row). ``movements`` (the case's,
    or a loader) is only read for a poder row.
    """
    if row.deadline_type == _PODER:
        loaded = movements() if callable(movements) else movements
        return obligation_is_ours(loaded, row.source_movement_id, side)
    return side != "demandante"


def case_vencidos(
    rows: Iterable[Any], today: date, side: str, movements: Movements
) -> list:
    """The S1 vencidos among ONE case's rows (pass every row of ``VENCIDO_TYPES``,
    any status, so the successor rule sees the open ones). Case-level filters
    (active, terminada, medida) are the caller's."""
    rows = list(rows)
    return [
        r for r in rows
        if is_vencido_row(r, today)
        and not has_open_successor(r, rows)
        and is_firm_plazo(r, side, movements)
    ]


# ---------------------------------------------------------------------------
# The firm-wide list
# ---------------------------------------------------------------------------


def _candidates(db: Session, today: date, scope: Collection[int] | None) -> list[tuple]:
    """SQL prefilter of the rule; ``is_vencido_row`` / ``is_late_filed_row`` decide."""
    from app.services.deadline_engine import medida_prejudicial_clause

    marked = or_(CaseDeadline.marked_by.isnot(None), CaseDeadline.marked_at.isnot(None))
    query = (
        db.query(CaseDeadline, Case)
        .join(Case, Case.id == CaseDeadline.case_id)
        .filter(
            CaseDeadline.deadline_type.in_(VENCIDO_TYPES),
            CaseDeadline.verdict.in_((_NO_CUMPLIDO, _FUERA_DE_PLAZO)),
            CaseDeadline.due_date < today,
            CaseDeadline.due_date >= today - timedelta(days=VENCIDOS_WINDOW_DAYS),
            ~and_(marked, CaseDeadline.status != _NO_CUMPLIDO),
            Case.status == "active",
            ~medida_prejudicial_clause(),
        )
    )
    if scope is not None:
        query = query.filter(Case.id.in_(list(scope)))
    return query.order_by(CaseDeadline.id).all()


def _open_rows_by_case(db: Session, rows: list[CaseDeadline]) -> dict[int, list]:
    """Open rows of the cases holding a superseded candidate. ONE query."""
    case_ids = {r.case_id for r in rows if r.status == "superseded"}
    if not case_ids:
        return {}
    out: dict[int, list] = {}
    for o in (
        db.query(CaseDeadline)
        .filter(
            CaseDeadline.case_id.in_(case_ids),
            CaseDeadline.deadline_type.in_(VENCIDO_TYPES),
            CaseDeadline.status.in_(_OPEN_STATUSES),
        )
        .all()
    ):
        out.setdefault(o.case_id, []).append(o)
    return out


def plazos_vencidos(
    db: Session, today: date, scope: Collection[int] | None = None
) -> PlazosVencidos:
    """The vencidos and the late-filed history as of ``today``.

    ``scope`` None = the whole firm; otherwise only those case ids.
    """
    from app.services.deadline_engine import _firm_side
    from app.services.deadline_semaforo import assess
    from app.services.semaforo_alerts import _confirmed_term
    from app.services.semaforo_panel import _collapse_same_case, _is_terminated, _row

    candidates = _candidates(db, today, scope)
    open_rows = _open_rows_by_case(db, [dl for dl, _ in candidates])
    sides: dict[int, str] = {}
    movements: dict[int, list] = {}

    def _movements_of(case_id: int) -> Callable[[], list]:
        def load() -> list:
            if case_id not in movements:
                movements[case_id] = (
                    db.query(Movement)
                    .filter(Movement.case_id == case_id)
                    .order_by(Movement.movement_date.asc(), Movement.id.asc())
                    .all()
                )
            return movements[case_id]
        return load

    pending: list[PanelRow] = []
    late: list[PanelRow] = []
    for dl, case in candidates:
        if is_vencido_row(dl, today):
            target = pending
        elif is_late_filed_row(dl, today):
            target = late
        else:
            continue
        if has_open_successor(dl, open_rows.get(dl.case_id, ())) or _is_terminated(case):
            continue
        if case.id not in sides:
            sides[case.id] = _firm_side(db, case)
        if not is_firm_plazo(dl, sides[case.id], _movements_of(case.id)):
            continue
        a = assess(dl.deadline_type, dl.triggered_at, today, _confirmed_term(dl))
        panel_row = _row(db, dl, case, today, a, None, dl.due_date, verdict=dl.verdict)
        panel_row.revisado = human_marked(dl)
        target.append(panel_row)
    for rows in (pending, late):
        rows.sort(key=lambda r: (r.due_date, r.deadline_id), reverse=True)
    return PlazosVencidos(
        vencidos=_collapse_same_case(pending),
        fuera_de_plazo=_collapse_same_case(late),
    )
