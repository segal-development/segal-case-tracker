"""S7.5/S9.4: scripts/recalcular_resumenes.py (re)computes resumen for a date range.

Dry run by default: it reports how many would change, become null or gain a plazo
line, and writes NOTHING. ``--aplicar`` writes the changed rows only and marks them
updated so the Sysgal feed serves them once more. Uses the injected SQLite ``db``
fixture, never ``SessionLocal``.
"""

from datetime import date, datetime

from app.models.case import Case
from app.models.court import Court
from app.models.document import Document
from app.models.lawyer import Lawyer
from app.models.movement import Movement
from scripts.recalcular_resumenes import compute, parse_args, reporte

_HEADER = (
    "C-5150-2026\nCAUSA ROL : C-5150-2026\nCARATULADO : COOPERATIVA NORTE/LAGOS\n\n"
    "Santiago, dos de diciembre de dos mil veintiséis\n"
)
_FOOTER = "\nProveyó don IGNACIO PAREDES SOTO, Juez Titular.\n"
_CITA = _HEADER + "Se cita a las partes a oír sentencia.\n" + _FOOTER
_TRASLADO = (
    _HEADER
    + "A lo principal, téngase por opuestas las excepciones; traslado al ejecutante para que "
    "las conteste dentro de quinto día.\n"
    + _FOOTER
)


def _seed(db):
    lawyer = Lawyer(rut="16021492-9", name="Estudio Ficticio")
    court = Court(code="RSC1", name="Juzgado de prueba", region="RM", type="civil")
    db.add_all([lawyer, court])
    db.commit()
    case = Case(lawyer_id=lawyer.id, court_id=court.id, rol="C-5150-2026", status="active")
    db.add(case)
    db.commit()

    def movement(folio, day, resumen, procedure="Resolución", description="Mero trámite"):
        return Movement(
            case_id=case.id, procedure=procedure, description=description, folio=folio,
            stage="Discusión", resumen=resumen,
            movement_date=datetime(2026, 12, day), created_at=datetime(2026, 12, day, 15),
        )

    # Stored with the S7 format (prefix + content / marker), as in production.
    cita = movement(
        "31", 2, "Resolución — Cita a oír sentencia (folio 31, etapa Discusión)\n"
        "Se cita a las partes a oír sentencia.",
    )
    traslado = movement("33", 2, "Resolución — Traslado (folio 33, etapa Discusión)")
    no_text = movement(
        "32", 3, "Escrito — Téngase presente (folio 32, etapa Discusión)\n(sin texto del documento)",
        procedure="Escrito",
    )
    already_null = movement("34", 4, None)
    outside = movement("40", 9, "Resolución — Fuera de rango (folio 40)\n(sin texto del documento)")
    db.add_all([cita, traslado, no_text, already_null, outside])
    db.commit()
    db.add_all([
        Document(case_id=case.id, movement_id=cita.id, status="stored", texto=_CITA),
        Document(case_id=case.id, movement_id=traslado.id, status="stored", texto=_TRASLADO),
    ])
    db.commit()
    return cita, traslado, no_text, already_null, outside


def _state(db):
    db.expire_all()
    return sorted((m.id, m.resumen, m.actualizado_at) for m in db.query(Movement).all())


def test_dry_run_reports_changes_nulls_and_plazos_and_writes_nothing(db):
    _seed(db)
    before = _state(db)

    assert parse_args(["--desde", "2026-12-01", "--hasta", "2026-12-05"]).aplicar is False
    report = compute(db, date(2026, 12, 1), date(2026, 12, 5))

    assert (report["total"], report["cambiados"], report["a_null"], report["con_plazo"]) == (
        4, 3, 1, 1,
    )
    assert report["aplicado"] is False
    assert reporte(report) == (
        "simulado: 4 movimientos, 3 con cambios (1 quedan en null, 1 ganan línea de plazo)."
    )
    assert _state(db) == before


def test_aplicar_writes_and_reemits_only_the_changed_and_is_idempotent(db):
    cita, traslado, no_text, already_null, outside = _seed(db)
    assert parse_args(["--desde", "2026-12-01", "--hasta", "2026-12-05", "--aplicar"]).aplicar

    report = compute(db, date(2026, 12, 1), date(2026, 12, 5), aplicar=True)

    assert (report["total"], report["cambiados"], report["aplicado"]) == (4, 3, True)
    assert reporte(report).startswith("listo: 4 movimientos, 3 con cambios")
    db.expire_all()
    assert cita.resumen == "Se cita a las partes a oír sentencia."
    assert traslado.resumen == (
        "A lo principal, téngase por opuestas las excepciones; traslado al ejecutante para que "
        "las conteste dentro de quinto día.\nPlazo: dentro de quinto día"
    )
    assert no_text.resumen is None
    for changed in (cita, traslado, no_text):
        assert changed.actualizado_at is not None
    assert (already_null.resumen, already_null.actualizado_at) == (None, None)
    assert outside.actualizado_at is None
    assert outside.resumen.endswith("(sin texto del documento)")

    after_first = _state(db)
    again = compute(db, date(2026, 12, 1), date(2026, 12, 5), aplicar=True)
    assert (again["cambiados"], again["a_null"], again["con_plazo"]) == (0, 0, 0)
    assert _state(db) == after_first
