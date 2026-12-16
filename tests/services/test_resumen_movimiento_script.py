"""S7.5: scripts/recalcular_resumenes.py (re)computes resumen for a date range.

Dry run by default: it reports and writes NOTHING. ``--aplicar`` writes the
changed rows and marks them updated so the Sysgal feed serves them once more.
Uses the injected SQLite ``db`` fixture, never ``SessionLocal``.
"""

from datetime import date, datetime

from app.models.case import Case
from app.models.court import Court
from app.models.document import Document
from app.models.lawyer import Lawyer
from app.models.movement import Movement
from scripts.recalcular_resumenes import compute, parse_args

_RESOLUCION = (
    "C-5150-2026\nCAUSA ROL : C-5150-2026\nCARATULADO : COOPERATIVA NORTE/LAGOS\n\n"
    "Santiago, dos de diciembre de dos mil veintiséis\n"
    "Se cita a las partes a oír sentencia.\n\n"
    "Proveyó don IGNACIO PAREDES SOTO, Juez Titular.\n"
)


def _seed(db):
    lawyer = Lawyer(rut="16021492-9", name="Estudio Ficticio")
    court = Court(code="RSC1", name="Juzgado de prueba", region="RM", type="civil")
    db.add_all([lawyer, court])
    db.commit()
    case = Case(lawyer_id=lawyer.id, court_id=court.id, rol="C-5150-2026", status="active")
    db.add(case)
    db.commit()
    inside = Movement(
        case_id=case.id, procedure="Resolución", description="Cita a oír sentencia",
        folio="31", stage="Discusión",
        movement_date=datetime(2026, 12, 2), created_at=datetime(2026, 12, 2, 15),
    )
    no_text = Movement(
        case_id=case.id, procedure="Escrito", description="Téngase presente",
        folio="32", movement_date=datetime(2026, 12, 3), created_at=datetime(2026, 12, 3, 15),
    )
    outside = Movement(
        case_id=case.id, procedure="Resolución", description="Fuera de rango",
        folio="40", movement_date=datetime(2026, 12, 9), created_at=datetime(2026, 12, 9, 15),
    )
    db.add_all([inside, no_text, outside])
    db.commit()
    db.add(Document(case_id=case.id, movement_id=inside.id, status="stored", texto=_RESOLUCION))
    db.commit()
    return inside, no_text, outside


def _state(db):
    db.expire_all()
    return sorted((m.id, m.resumen, m.actualizado_at) for m in db.query(Movement).all())


def test_dry_run_is_the_default_and_writes_nothing(db):
    _seed(db)
    before = _state(db)

    assert parse_args(["--desde", "2026-12-01", "--hasta", "2026-12-05"]).aplicar is False
    report = compute(db, date(2026, 12, 1), date(2026, 12, 5))

    assert report["total"] == 2
    assert report["cambiados"] == 2
    assert report["aplicado"] is False
    assert _state(db) == before


def test_aplicar_writes_range_marks_updated_and_is_idempotent(db):
    inside, no_text, outside = _seed(db)
    assert parse_args(["--desde", "2026-12-01", "--hasta", "2026-12-05", "--aplicar"]).aplicar

    report = compute(db, date(2026, 12, 1), date(2026, 12, 5), aplicar=True)

    assert (report["total"], report["cambiados"], report["aplicado"]) == (2, 2, True)
    db.expire_all()
    assert inside.resumen == (
        "Resolución — Cita a oír sentencia (folio 31, etapa Discusión)\n"
        "Se cita a las partes a oír sentencia."
    )
    assert no_text.resumen == "Escrito — Téngase presente (folio 32)\n(sin texto del documento)"
    assert inside.actualizado_at is not None and no_text.actualizado_at is not None
    assert (outside.resumen, outside.actualizado_at) == (None, None)

    after_first = _state(db)
    again = compute(db, date(2026, 12, 1), date(2026, 12, 5), aplicar=True)
    assert again["cambiados"] == 0
    assert _state(db) == after_first
