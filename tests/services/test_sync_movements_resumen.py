"""S9.3: a newly stored movement has a null ``resumen`` (its document text arrives later).

Before S9 the insert stored a prefix-only resumen after the ``sysgal_feed_desde``
activation. The resumen now carries only document content, so the insert stores NULL
and does not read the setting at all: the per-case sync pays no round-trip for it
(tests/services/test_roundtrips_per_case.py). The downloader computes it with the text.
"""

from datetime import datetime, timedelta

import pytest
from sqlalchemy import event

from app.models.case import Case
from app.models.court import Court
from app.models.lawyer import Lawyer
from app.models.movement import Movement
from app.services import app_settings
from app.services.sync_service import ScrapedMovement, SyncService


@pytest.fixture(autouse=True)
def _fresh_feed_desde_cache():
    app_settings.clear_sysgal_feed_desde_cache()
    yield
    app_settings.clear_sysgal_feed_desde_cache()


def _case(db):
    lawyer = Lawyer(rut="16021492-9", name="Estudio Ficticio")
    court = Court(code="RSM1", name="Juzgado de prueba", region="RM", type="civil")
    db.add_all([lawyer, court])
    db.commit()
    case = Case(lawyer_id=lawyer.id, court_id=court.id, rol="C-7310-2026", status="active")
    db.add(case)
    db.commit()
    return case


def _scraped(folio, descripcion="Téngase presente"):
    return ScrapedMovement(
        folio=folio,
        fecha="10/12/2026",
        tipo_tramite="Resolución",
        descripcion=descripcion,
        etapa="Discusión",
    )


def _activate(db, value):
    app_settings.set_text(db, app_settings.KEY_SYSGAL_FEED_DESDE, value)
    db.commit()
    app_settings.clear_sysgal_feed_desde_cache()


def _sync(db, case, *scraped):
    SyncService(db).sync_movements(case.id, list(scraped), silent=True)


def test_new_movement_after_activation_stores_null_resumen(db):
    case = _case(db)
    yesterday = (datetime.utcnow() - timedelta(days=1)).date().isoformat()
    _activate(db, yesterday)

    _sync(db, case, _scraped("7"))

    movement = db.query(Movement).one()
    assert movement.resumen is None
    assert movement.actualizado_at is None  # first serve is by created_at


def test_activation_in_the_future_computes_nothing(db):
    case = _case(db)
    tomorrow = (datetime.utcnow() + timedelta(days=2)).date().isoformat()
    _activate(db, tomorrow)

    _sync(db, case, _scraped("7"))

    assert db.query(Movement).one().resumen is None


@pytest.mark.parametrize("value", [None, "", "no-es-fecha"])
def test_unset_or_invalid_setting_computes_nothing(db, value):
    """PRESERVE: without the setting the insert is exactly as before."""
    case = _case(db)
    if value is not None:
        _activate(db, value)

    _sync(db, case, _scraped("7"), _scraped("8", "Se cita a oír sentencia"))

    rows = db.query(Movement).order_by(Movement.folio).all()
    assert [(m.folio, m.resumen, m.actualizado_at) for m in rows] == [
        ("7", None, None),
        ("8", None, None),
    ]


def test_existing_movement_is_not_recomputed(db):
    case = _case(db)
    _sync(db, case, _scraped("7"))  # stored before the activation
    _activate(db, (datetime.utcnow() - timedelta(days=1)).date().isoformat())

    _sync(db, case, _scraped("7"), _scraped("8"))

    rows = {m.folio: m.resumen for m in db.query(Movement).all()}
    assert rows == {"7": None, "8": None}


def test_insert_reads_no_setting_even_with_a_cold_cache(db):
    case = _case(db)
    _activate(db, (datetime.utcnow() - timedelta(days=1)).date().isoformat())  # cold cache

    reads = {"n": 0}

    def listener(conn, cursor, statement, parameters, context, executemany):
        if "app_text_settings" in statement:
            reads["n"] += 1

    engine = db.get_bind()
    event.listen(engine, "before_cursor_execute", listener)
    try:
        _sync(db, case, *(_scraped(str(n)) for n in range(1, 7)))
    finally:
        event.remove(engine, "before_cursor_execute", listener)

    assert reads["n"] == 0
    assert db.query(Movement).count() == 6
    assert db.query(Movement).filter(Movement.resumen.isnot(None)).count() == 0
