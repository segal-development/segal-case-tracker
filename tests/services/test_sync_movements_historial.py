"""S8.1: a movement inserted while loading a case's history is ``es_historial``.

History = the case had no stored movements before this sync (its first load), or
the silent initial load (``sync_movements(..., silent=True)``). Every other insert
is a new movement (``es_historial`` false). Decided from the movement map the sync
already preloads, so no round-trip is added (tests/services/test_roundtrips_per_case.py).
"""

from app.models.case import Case
from app.models.court import Court
from app.models.lawyer import Lawyer
from app.models.movement import Movement
from app.services.sync_service import ScrapedMovement, SyncService


def _case(db):
    lawyer = Lawyer(rut="16021492-9", name="Estudio Ficticio")
    court = Court(code="HIS1", name="Juzgado de prueba", region="RM", type="civil")
    db.add_all([lawyer, court])
    db.commit()
    case = Case(lawyer_id=lawyer.id, court_id=court.id, rol="C-8100-2026", status="active")
    db.add(case)
    db.commit()
    return case


def _scraped(folio):
    return ScrapedMovement(
        folio=folio,
        fecha="10/12/2026",
        tipo_tramite="Resolución",
        descripcion=f"Movimiento {folio}",
        etapa="Discusión",
    )


def _flags(db):
    return {m.folio: m.es_historial for m in db.query(Movement).all()}


def test_first_load_of_a_case_without_movements_is_historial(db):
    case = _case(db)

    new_count, _ = SyncService(db).sync_movements(case.id, [_scraped("1"), _scraped("2")])

    assert new_count == 2
    assert _flags(db) == {"1": True, "2": True}


def test_new_movement_in_a_later_sync_is_not_historial(db):
    case = _case(db)
    SyncService(db).sync_movements(case.id, [_scraped("1")])

    new_count, _ = SyncService(db).sync_movements(case.id, [_scraped("1"), _scraped("2")])

    assert new_count == 1
    assert _flags(db) == {"1": True, "2": False}


def test_silent_load_is_historial_even_when_the_case_has_movements(db):
    case = _case(db)
    SyncService(db).sync_movements(case.id, [_scraped("1")])
    SyncService(db).sync_movements(case.id, [_scraped("2")])

    new_count, _ = SyncService(db).sync_movements(case.id, [_scraped("3")], silent=True)

    assert new_count == 1
    assert _flags(db) == {"1": True, "2": False, "3": True}


# S8.4: a movement first seen now but dated more than 30 days before detection is history too.
def _scraped_on(folio, fecha):
    return ScrapedMovement(
        folio=folio,
        fecha=fecha.strftime("%d/%m/%Y"),
        tipo_tramite="Resolución",
        descripcion=f"Movimiento {folio}",
        etapa="Discusión",
    )


def test_late_appearing_movement_older_than_30_days_is_historial(db):
    from datetime import datetime, timedelta

    case = _case(db)
    SyncService(db).sync_movements(case.id, [_scraped("1")])
    viejo = datetime.utcnow() - timedelta(days=45)

    new_count, _ = SyncService(db).sync_movements(case.id, [_scraped("1"), _scraped_on("2", viejo)])

    assert new_count == 1
    assert _flags(db)["2"] is True


def test_new_movement_within_30_days_is_not_historial(db):
    """PRESERVE: a recent new movement (here 29 days old) still reaches the Sysgal feed."""
    from datetime import datetime, timedelta

    case = _case(db)
    SyncService(db).sync_movements(case.id, [_scraped("1")])
    reciente = datetime.utcnow() - timedelta(days=29)

    SyncService(db).sync_movements(case.id, [_scraped("1"), _scraped_on("2", reciente)])

    assert _flags(db)["2"] is False
