"""estacion-resiliencia S2 (L10): background confirmation also yields while tracking is cut by
per-case timeouts ("partial"), not only when syncs fail outright."""
from datetime import datetime, timedelta

from app.models.lawyer import Lawyer
from app.models.sync_history import SyncHistory
from app.services import pjud_busqueda_fecha as svc

CORTE = "3 consecutive per-case timeouts; batch stopped"


def _hist(db, filas):
    lw = Lawyer(rut="1-9", name="L", email="l@x.cl")
    db.add(lw)
    db.flush()
    base = datetime.utcnow() - timedelta(hours=1)
    for i, (estado, error) in enumerate(filas):  # oldest first
        db.add(SyncHistory(lawyer_id=lw.id, competencia="civil", status=estado, error_message=error,
                           started_at=base + timedelta(minutes=i)))
    db.commit()


def test_three_runs_cut_by_per_case_timeouts_count_as_tracking_in_trouble(db):
    _hist(db, [("partial", CORTE)] * 3)
    assert svc.seguimiento_fallando(db) is True


def test_a_mix_of_failed_and_timeout_cuts_counts_too(db):
    _hist(db, [("failed", "x"), ("partial", CORTE), ("failed", "y")])
    assert svc.seguimiento_fallando(db) is True


def test_a_partial_for_another_reason_does_not(db):
    _hist(db, [("partial", CORTE), ("partial", "otro motivo"), ("partial", CORTE)])
    assert svc.seguimiento_fallando(db) is False


def test_one_completed_run_clears_it(db):
    _hist(db, [("partial", CORTE), ("partial", CORTE), ("completed", None)])
    assert svc.seguimiento_fallando(db) is False
