"""plazos_vencidos: ONE rule and ONE list of vencidos for every screen (S1).

A vencido is a fatal plazo whose escrito was NEVER filed (verdict
``no_cumplido``), due within the last 60 days, the firm's own, on an active
case, collapsed like the semáforo. A plazo filed LATE (``fuera_de_plazo``) is
history, never pending.

The scenario is L6 (prod reconciliation 23/12) in miniature: the real
"sin presentar" rows keep status active / expired / superseded, while status
``no_cumplido`` marks plazos whose escrito was filed late.
"""

from datetime import date, datetime, timedelta

import pytest

from app.models.case import Case
from app.models.case_deadline import CaseDeadline
from app.models.case_litigante import CaseLitigante
from app.models.court import Court
from app.models.lawyer import Lawyer
from app.models.movement import Movement
from app.services.plazos_vencidos import (
    VENCIDO_TYPES,
    VENCIDOS_WINDOW_DAYS,
    is_vencido_row,
    plazos_vencidos,
)

TODAY = date(2026, 11, 16)
EXC = "excepciones_8d"


@pytest.fixture
def world(db):
    ana = Lawyer(rut="16021492-9", name="Ana Pérez", email="ana@segal.cl", role="lawyer", is_active=True)
    court = Court(code="PV-1", name="1º Juzgado Civil", region="RM", type="civil")
    db.add_all([ana, court])
    db.commit()
    return {"ana": ana, "court": court}


def _case(db, world, rol, lawyer=None, **kw):
    case = Case(
        lawyer_id=(lawyer or world["ana"]).id, court_id=world["court"].id, rol=rol,
        competencia="civil", plaintiff="Banco X", defendant="Deudor",
        status=kw.pop("status", "active"), **kw,
    )
    db.add(case)
    db.commit()
    return case


def _row(db, case, *, late, status, verdict, dtype=EXC, **kw):
    due = TODAY - timedelta(days=late)
    row = CaseDeadline(
        case_id=case.id, deadline_type=dtype, due_date=due,
        triggered_at=due - timedelta(days=12), status=status, verdict=verdict, **kw,
    )
    db.add(row)
    db.commit()
    return row


def _ids(rows):
    return sorted(r.deadline_id for r in rows)


class TestL6Scenario:
    def test_no_cumplido_with_status_active_is_a_vencido(self, db, world) -> None:
        row = _row(db, _case(db, world, "C-1-2026"), late=5, status="active", verdict="no_cumplido")

        out = plazos_vencidos(db, TODAY)

        assert _ids(out.vencidos) == [row.id]
        assert out.fuera_de_plazo == []

    def test_no_cumplido_with_status_expired_is_a_vencido(self, db, world) -> None:
        row = _row(db, _case(db, world, "C-2-2026"), late=12, status="expired", verdict="no_cumplido")

        assert _ids(plazos_vencidos(db, TODAY).vencidos) == [row.id]

    def test_superseded_no_cumplido_without_successor_is_a_vencido(self, db, world) -> None:
        row = _row(db, _case(db, world, "C-3-2026"), late=20, status="superseded", verdict="no_cumplido")

        assert _ids(plazos_vencidos(db, TODAY).vencidos) == [row.id]

    def test_filed_late_is_history_not_pending(self, db, world) -> None:
        """Status ``no_cumplido`` + verdict ``fuera_de_plazo``: the escrito WAS filed."""
        row = _row(db, _case(db, world, "C-4-2026"), late=32, status="no_cumplido", verdict="fuera_de_plazo")

        out = plazos_vencidos(db, TODAY)

        assert out.vencidos == []
        assert _ids(out.fuera_de_plazo) == [row.id]
        assert out.fuera_de_plazo[0].verdict == "fuera_de_plazo"

    def test_status_no_cumplido_without_verdict_is_not_a_vencido(self, db, world) -> None:
        _row(db, _case(db, world, "C-5-2026"), late=10, status="no_cumplido", verdict=None)

        out = plazos_vencidos(db, TODAY)

        assert out.vencidos == [] and out.fuera_de_plazo == []


class TestHumanMarks:
    def test_row_marked_resolved_by_a_human_is_excluded(self, db, world) -> None:
        _row(
            db, _case(db, world, "C-6-2026"), late=10, status="cumplido", verdict="no_cumplido",
            marked_by=world["ana"].id, marked_at=datetime(2026, 11, 10),
        )
        _row(
            db, _case(db, world, "C-7-2026"), late=10, status="active", verdict="no_cumplido",
            marked_at=datetime(2026, 11, 10),
        )
        _row(
            db, _case(db, world, "C-8-2026"), late=10, status="cumplido", verdict="fuera_de_plazo",
            marked_by=world["ana"].id, marked_at=datetime(2026, 11, 10),
        )

        out = plazos_vencidos(db, TODAY)

        assert out.vencidos == [] and out.fuera_de_plazo == []

    def test_row_a_human_confirmed_as_no_cumplido_stays(self, db, world) -> None:
        row = _row(
            db, _case(db, world, "C-9-2026"), late=10, status="no_cumplido", verdict="no_cumplido",
            marked_by=world["ana"].id, marked_at=datetime(2026, 11, 10),
        )

        (listed,) = plazos_vencidos(db, TODAY).vencidos
        assert listed.deadline_id == row.id
        assert listed.revisado is True

    def test_unmarked_vencido_is_not_revisado(self, db, world) -> None:
        _row(db, _case(db, world, "C-90-2026"), late=10, status="expired", verdict="no_cumplido")

        (listed,) = plazos_vencidos(db, TODAY).vencidos
        assert listed.revisado is False


class TestWindow:
    def test_window_is_60_days(self) -> None:
        assert VENCIDOS_WINDOW_DAYS == 60

    def test_60_days_late_is_in_61_is_out(self, db, world) -> None:
        inside = _row(db, _case(db, world, "C-10-2026"), late=60, status="expired", verdict="no_cumplido")
        _row(db, _case(db, world, "C-11-2026"), late=61, status="expired", verdict="no_cumplido")
        late_in = _row(db, _case(db, world, "C-12-2026"), late=60, status="no_cumplido", verdict="fuera_de_plazo")
        _row(db, _case(db, world, "C-13-2026"), late=61, status="no_cumplido", verdict="fuera_de_plazo")

        out = plazos_vencidos(db, TODAY)

        assert _ids(out.vencidos) == [inside.id]
        assert _ids(out.fuera_de_plazo) == [late_in.id]

    def test_due_today_is_not_yet_a_vencido(self, db, world) -> None:
        _row(db, _case(db, world, "C-14-2026"), late=0, status="active", verdict="no_cumplido")

        assert plazos_vencidos(db, TODAY).vencidos == []


class TestSupersededCountsOnce:
    def test_superseded_with_an_active_overdue_successor_counts_once(self, db, world) -> None:
        case = _case(db, world, "C-15-2026")
        _row(db, case, late=30, status="superseded", verdict="no_cumplido")
        successor = _row(db, case, late=5, status="active", verdict="no_cumplido")

        assert _ids(plazos_vencidos(db, TODAY).vencidos) == [successor.id]

    def test_superseded_with_a_live_successor_is_not_a_vencido(self, db, world) -> None:
        case = _case(db, world, "C-16-2026")
        _row(db, case, late=30, status="superseded", verdict="no_cumplido")
        _row(db, case, late=-3, status="active", verdict=None)

        assert plazos_vencidos(db, TODAY).vencidos == []

    def test_successor_of_another_plazo_type_does_not_hide_it(self, db, world) -> None:
        case = _case(db, world, "C-17-2026")
        lost = _row(db, case, late=30, status="superseded", verdict="no_cumplido")
        _row(db, case, late=-3, status="active", verdict=None, dtype="observaciones_prueba_6d")

        assert _ids(plazos_vencidos(db, TODAY).vencidos) == [lost.id]


def _mv(db, case, late, procedure, description):
    mv = Movement(
        case_id=case.id, stage="Excepciones", procedure=procedure, description=description,
        movement_date=datetime.combine(TODAY - timedelta(days=late), datetime.min.time()),
    )
    db.add(mv)
    db.commit()
    return mv


def _poder_row(db, case, *, ours=True, late=15, verdict="no_cumplido"):
    """A lapsed ``acreditar_poder_3d``; ours when it answers our excepciones filing."""
    if ours:
        _mv(db, case, late + 15, "Escrito", "Opone excepciones")
    trigger = _mv(db, case, late + 5, "Resolución", "Previo a proveer, acredite poder")
    return _row(
        db, case, late=late, status="expired", verdict=verdict,
        dtype="acreditar_poder_3d", source_movement_id=trigger.id,
    )


class TestTypes:
    """Marcelo 23/12: the poder is a fatal plazo too; the appeal is a right."""

    def test_types_are_excepciones_and_poder(self) -> None:
        assert sorted(VENCIDO_TYPES) == ["acreditar_poder_3d", "excepciones_8d"]

    def test_lapsed_poder_of_the_firm_is_a_vencido(self, db, world) -> None:
        row = _poder_row(db, _case(db, world, "C-60-2026"))

        assert _ids(plazos_vencidos(db, TODAY).vencidos) == [row.id]

    def test_poder_filed_late_is_history(self, db, world) -> None:
        row = _poder_row(db, _case(db, world, "C-61-2026"), verdict="fuera_de_plazo")

        out = plazos_vencidos(db, TODAY)

        assert out.vencidos == [] and _ids(out.fuera_de_plazo) == [row.id]

    def test_poder_that_is_not_the_firms_is_out(self, db, world) -> None:
        _poder_row(db, _case(db, world, "C-62-2026"), ours=False)

        assert plazos_vencidos(db, TODAY).vencidos == []

    def test_apelacion_is_still_excluded(self, db, world) -> None:
        _row(db, _case(db, world, "C-63-2026"), late=5, status="expired",
             verdict="no_cumplido", dtype="apelacion_5d")

        assert plazos_vencidos(db, TODAY).vencidos == []


class TestRowPredicate:
    """``is_vencido_row``: the row-level half of the rule, shared with the engine."""

    @pytest.mark.parametrize("status", ["active", "expired", "superseded", "no_cumplido"])
    def test_never_filed_inside_the_window_is_a_vencido_whatever_the_status(self, status) -> None:
        row = CaseDeadline(deadline_type=EXC, due_date=TODAY - timedelta(days=60),
                           status=status, verdict="no_cumplido")
        assert is_vencido_row(row, TODAY) is True

    @pytest.mark.parametrize(
        "kw",
        [
            {"verdict": "fuera_de_plazo"},
            {"verdict": None},
            {"due_date": TODAY - timedelta(days=61)},
            {"due_date": TODAY},
            {"deadline_type": "apelacion_5d"},
            {"status": "cumplido", "marked_at": datetime(2026, 11, 10)},
            {"status": "active", "marked_by": 1},
        ],
    )
    def test_everything_else_is_not(self, kw) -> None:
        base = {"deadline_type": EXC, "due_date": TODAY - timedelta(days=5),
                "status": "expired", "verdict": "no_cumplido"}
        assert is_vencido_row(CaseDeadline(**{**base, **kw}), TODAY) is False

    def test_human_no_cumplido_mark_stays(self) -> None:
        row = CaseDeadline(deadline_type=EXC, due_date=TODAY - timedelta(days=5), status="no_cumplido",
                           verdict="no_cumplido", marked_by=1, marked_at=datetime(2026, 11, 10))
        assert is_vencido_row(row, TODAY) is True

    def test_escalation_predicate_is_the_rule_minus_human_marks(self) -> None:
        """L7: the list and the flag use ``is_vencido_row``; colour and escalation use
        ``needs_attention``, which also drops any row a human marked (reviewed)."""
        from app.services.escalamiento_plazos import is_unreviewed_fatal_vencido
        from app.services.plazos_vencidos import needs_attention

        rows = [
            CaseDeadline(deadline_type=dt, due_date=TODAY - timedelta(days=late), status=st,
                         verdict=v, marked_at=marked)
            for dt in (EXC, "acreditar_poder_3d", "apelacion_5d")
            for late in (0, 5, 60, 61)
            for st in ("active", "expired", "superseded", "no_cumplido")
            for v in (None, "no_cumplido", "fuera_de_plazo")
            for marked in (None, datetime(2026, 11, 10))
        ]
        expected = [is_vencido_row(r, TODAY) and r.marked_at is None for r in rows]
        assert [needs_attention(r, TODAY) for r in rows] == expected
        assert [is_unreviewed_fatal_vencido(r, TODAY) for r in rows] == expected

    def test_human_no_cumplido_mark_is_listed_but_needs_no_attention(self) -> None:
        from app.services.plazos_vencidos import needs_attention

        row = CaseDeadline(deadline_type=EXC, due_date=TODAY - timedelta(days=5), status="no_cumplido",
                           verdict="no_cumplido", marked_by=1, marked_at=datetime(2026, 11, 10))
        assert is_vencido_row(row, TODAY) is True
        assert needs_attention(row, TODAY) is False


class TestSameFiltersAsTheSemaforo:
    def test_counterparty_archived_terminated_and_non_fatal_are_out(self, db, world) -> None:
        theirs = _case(db, world, "C-20-2026")
        db.add(CaseLitigante(
            case_id=theirs.id, participante="AB.DTE", rut=world["ana"].rut,
            persona_type="NATURAL", nombre="Ana", natural_key="k-pv-1",
        ))
        db.commit()
        _row(db, theirs, late=5, status="expired", verdict="no_cumplido")
        _row(db, _case(db, world, "C-21-2026", status="archived"), late=5, status="expired", verdict="no_cumplido")
        _row(db, _case(db, world, "C-22-2026", procedural_state="terminada"), late=5,
             status="expired", verdict="no_cumplido")
        _row(db, _case(db, world, "C-23-2026"), late=5, status="expired", verdict="no_cumplido",
             dtype="apelacion_5d")

        out = plazos_vencidos(db, TODAY)

        assert out.vencidos == [] and out.fuera_de_plazo == []

    def test_same_case_under_two_lawyers_collapses_to_the_oldest_row(self, db, world) -> None:
        otro = Lawyer(rut="33333333-3", name="Otro Abogado", email="o@segal.cl", role="lawyer", is_active=True)
        db.add(otro)
        db.commit()
        first = _row(db, _case(db, world, "C-30-2026"), late=5, status="expired", verdict="no_cumplido")
        twin = _case(db, world, "C-30-2026", lawyer=otro)
        _row(db, twin, late=5, status="expired", verdict="no_cumplido")

        (row,) = plazos_vencidos(db, TODAY).vencidos

        assert row.deadline_id == first.id
        assert row.abogados == ["Ana Pérez", "Otro Abogado"]

    def test_scope_restricts_to_the_given_cases(self, db, world) -> None:
        mine = _row(db, _case(db, world, "C-40-2026"), late=5, status="expired", verdict="no_cumplido")
        _row(db, _case(db, world, "C-41-2026"), late=5, status="expired", verdict="no_cumplido")

        out = plazos_vencidos(db, TODAY, {mine.case_id})

        assert _ids(out.vencidos) == [mine.id]

    def test_newest_first(self, db, world) -> None:
        old = _row(db, _case(db, world, "C-50-2026"), late=40, status="expired", verdict="no_cumplido")
        new = _row(db, _case(db, world, "C-51-2026"), late=3, status="expired", verdict="no_cumplido")

        assert [r.deadline_id for r in plazos_vencidos(db, TODAY).vencidos] == [new.id, old.id]
