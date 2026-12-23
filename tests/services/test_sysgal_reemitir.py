"""S10/S11: when a Sysgal causa gains or loses its link to a case, the sync re-emits that case's feed movements.

Re-emit = ``Movement.actualizado_at`` moves to now, so ``cursor=actualizado`` serves the movement again,
with ``motivo_reemision`` "gana_causa" (S10) or "pierde_causa" (S11). Only feed movements (not
historial, stored at/after ``sysgal_feed_desde``) of the case and its cuaderno siblings (same ROL and
court) are re-emitted. Sysgal is a fake client.
"""

from datetime import datetime
from typing import cast

import pytest

from app.models.case import Case
from app.models.court import Court
from app.models.lawyer import Lawyer
from app.models.movement import Movement, mark_movement_content_updated
from app.models.sysgal_causa import SysgalCausa
from app.services import app_settings
from app.services.sysgal_causas import sync_sysgal_causas
from app.services.sysgal_client import SysgalCausaDTO, SysgalClient

ROL = "C-100-2026"
ACTIVATION = "2026-12-01T00:00:00+00:00"
AFTER = datetime(2026, 12, 10, 12, 0)
BEFORE = datetime(2026, 11, 20, 12, 0)


class FakeClient:
    def __init__(self, causas=()):
        self._causas = list(causas)

    def usuarios(self):
        return []

    def iter_causas(self, **kwargs):
        yield from self._causas


def _dto(sid=10, rol=ROL, tribunal="Juzgado Uno", updated=datetime(2026, 12, 20), **kw):
    return SysgalCausaDTO(sysgal_id=sid, rol=rol, tribunal=tribunal, abogado_sysgal_id=1,
                          abogado_nombre="Ana", updated_at=updated, estado="activa", **kw)


@pytest.fixture(autouse=True)
def _fresh_feed_desde_cache():
    app_settings.clear_sysgal_feed_desde_cache()
    yield
    app_settings.clear_sysgal_feed_desde_cache()


@pytest.fixture
def lawyer(db):
    lw = Lawyer(rut="16021492-9", name="Estudio Ficticio", email="ana@firm.cl")
    db.add(lw)
    db.flush()
    return lw


@pytest.fixture
def court(db):
    c = Court(code="A", name="Juzgado Uno", region="RM", type="civil")
    db.add(c)
    db.flush()
    return c


def _case(db, lawyer, court, rol=ROL, procedure=None):
    case = Case(lawyer_id=lawyer.id, court_id=court.id, rol=rol, procedure=procedure, competencia="civil")
    db.add(case)
    db.flush()
    return case


def _movement(db, case, created_at=AFTER, es_historial=False):
    mov = Movement(case_id=case.id, description="Téngase presente", movement_date=created_at,
                   created_at=created_at, es_historial=es_historial)
    db.add(mov)
    db.flush()
    return mov


def _activate(db, value=ACTIVATION):
    app_settings.set_text(db, app_settings.KEY_SYSGAL_FEED_DESDE, value)
    db.commit()
    app_settings.clear_sysgal_feed_desde_cache()


def _existing_row(db, case_id, sid=10, rol=ROL):
    db.add(SysgalCausa(sysgal_id=sid, rol=rol, rol_norm=rol, tribunal="Juzgado Uno", case_id=case_id,
                       eliminada=False, estado="activa", sysgal_updated_at=datetime(2026, 12, 1)))
    db.flush()


def _sync(db, causas, full=False):
    return sync_sysgal_causas(db, cast(SysgalClient, FakeClient(causas)), full=full)


def _reemitted(db, *movements):
    db.expire_all()
    return {m.id for m in movements if db.get(Movement, m.id).actualizado_at is not None}


def _motivos(db, *movements):
    db.expire_all()
    return {m.id: db.get(Movement, m.id).motivo_reemision for m in movements}


@pytest.mark.parametrize("pre_existing_row", [True, False], ids=["unlinked-row", "new-row"])
def test_gaining_a_link_reemits_only_that_cases_feed_movements(db, lawyer, court, pre_existing_row):
    case = _case(db, lawyer, court)
    unrelated = _case(db, lawyer, court, rol="C-200-2026")
    feed = _movement(db, case)
    historial = _movement(db, case, es_historial=True)
    pre_activation = _movement(db, case, created_at=BEFORE)
    other_case = _movement(db, unrelated)
    if pre_existing_row:
        _existing_row(db, None)
    _activate(db)

    stats = _sync(db, [_dto()], full=True)

    assert db.query(SysgalCausa).filter_by(sysgal_id=10).one().case_id == case.id
    assert _reemitted(db, feed, historial, pre_activation, other_case) == {feed.id}
    assert _motivos(db, feed, historial, pre_activation, other_case) == {
        feed.id: "gana_causa", historial.id: None, pre_activation.id: None, other_case.id: None
    }
    assert stats["reemitidos"] == 1
    assert stats["reemitidos_pierde"] == 0


def test_relink_from_another_case_reemits_old_case_pierde_and_new_case_gana(db, lawyer, court):
    """S11.2 (replaces S10.3 for X -> Y): the old case X loses its causa, the new case Y gains it."""
    old = _case(db, lawyer, court, rol="C-300-2026")
    case = _case(db, lawyer, court)
    old_mov = _movement(db, old)
    new_mov = _movement(db, case)
    _existing_row(db, old.id)  # X -> Y: Sysgal now reports the ROL of the other case
    _activate(db)

    stats = _sync(db, [_dto()], full=True)

    assert db.query(SysgalCausa).one().case_id == case.id
    assert _reemitted(db, old_mov, new_mov) == {old_mov.id, new_mov.id}
    assert _motivos(db, old_mov, new_mov) == {old_mov.id: "pierde_causa", new_mov.id: "gana_causa"}
    assert stats["reemitidos"] == 1
    assert stats["reemitidos_pierde"] == 1


def test_losing_the_link_reemits_the_old_case_and_its_cuadernos_with_pierde_causa(db, lawyer, court):
    """S11.2 (replaces S10.3 for X -> null): only feed movements of X and its siblings (S11.4)."""
    other_court = Court(code="B", name="Juzgado Dos", region="RM", type="civil")
    db.add(other_court)
    db.flush()
    principal = _case(db, lawyer, court, procedure="Principal")
    cuaderno = _case(db, lawyer, court, procedure="Incidente")
    same_rol_other_court = _case(db, lawyer, other_court)
    feed = _movement(db, principal)
    cuaderno_feed = _movement(db, cuaderno)
    historial = _movement(db, principal, es_historial=True)
    pre_activation = _movement(db, principal, created_at=BEFORE)
    other_court_mov = _movement(db, same_rol_other_court)
    _existing_row(db, principal.id)
    _activate(db)

    stats = _sync(db, [_dto(rol="C-999-2026")], full=True)  # Sysgal corrected the ROL: no match

    assert db.query(SysgalCausa).one().case_id is None
    movs = (feed, cuaderno_feed, historial, pre_activation, other_court_mov)
    assert _reemitted(db, *movs) == {feed.id, cuaderno_feed.id}
    assert _motivos(db, *movs) == {
        feed.id: "pierde_causa", cuaderno_feed.id: "pierde_causa",
        historial.id: None, pre_activation.id: None, other_court_mov.id: None,
    }
    assert stats["reemitidos"] == 0
    assert stats["reemitidos_pierde"] == 2


@pytest.mark.parametrize("order", ["lose-first", "gain-first"])
def test_a_movement_that_loses_and_gains_in_one_sync_ends_with_gana_causa(db, lawyer, court, order):
    """S11.2: within one batch the losses are applied first and the gains last, so the gain wins."""
    case = _case(db, lawyer, court)
    feed = _movement(db, case)
    _existing_row(db, case.id, sid=10)
    _activate(db)
    lose, gain = _dto(sid=10, rol="C-999-2026"), _dto(sid=11)  # causa 10 drops it, causa 11 takes it

    stats = _sync(db, [lose, gain] if order == "lose-first" else [gain, lose], full=True)

    assert db.query(SysgalCausa).filter_by(sysgal_id=11).one().case_id == case.id
    assert _motivos(db, feed) == {feed.id: "gana_causa"}
    assert stats["reemitidos"] == 1
    assert stats["reemitidos_pierde"] == 0


def test_a_later_content_reemission_resets_the_motivo(db, lawyer, court):
    """S11.3: any other re-emission (late text, recomputed resumen) serves the movement with null."""
    case = _case(db, lawyer, court)
    feed = _movement(db, case)
    _existing_row(db, case.id)
    _activate(db)
    _sync(db, [_dto(rol="C-999-2026")], full=True)
    assert _motivos(db, feed) == {feed.id: "pierde_causa"}
    first = db.get(Movement, feed.id).actualizado_at

    mark_movement_content_updated(db, feed.id)
    db.commit()

    db.expire_all()
    assert db.get(Movement, feed.id).motivo_reemision is None
    assert db.get(Movement, feed.id).actualizado_at >= first


def test_cuaderno_siblings_of_the_linked_case_are_reemitted(db, lawyer, court):
    other_court = Court(code="B", name="Juzgado Dos", region="RM", type="civil")
    db.add(other_court)
    db.flush()
    principal = _case(db, lawyer, court, procedure="Principal")
    cuaderno = _case(db, lawyer, court, procedure="Incidente")
    same_rol_other_court = _case(db, lawyer, other_court)
    movs = [_movement(db, principal), _movement(db, cuaderno), _movement(db, same_rol_other_court)]
    _activate(db)

    stats = _sync(db, [_dto()], full=True)

    assert db.query(SysgalCausa).one().case_id == principal.id
    assert _reemitted(db, *movs) == {movs[0].id, movs[1].id}
    assert stats["reemitidos"] == 2


def test_link_gained_by_the_rematch_of_unlinked_causas_is_reemitted(db, lawyer, court):
    _existing_row(db, None)  # unlinked active causa; Sysgal reports no change for it
    case = _case(db, lawyer, court)  # the case appears later (e.g. incorporated from Sysgal)
    feed = _movement(db, case)
    _activate(db)

    stats = _sync(db, [])

    assert db.query(SysgalCausa).one().case_id == case.id
    assert stats["reenlazadas"] == 1
    assert _reemitted(db, feed) == {feed.id}
    assert _motivos(db, feed) == {feed.id: "gana_causa"}
    assert stats["reemitidos"] == 1


@pytest.mark.parametrize("scenario", ["unchanged", "new-row-without-match"])
def test_no_reemission_without_a_link_change(db, lawyer, court, scenario):
    case = _case(db, lawyer, court)
    feed = _movement(db, case)
    if scenario == "unchanged":
        _existing_row(db, case.id)
        dto = _dto()
    else:
        dto = _dto(sid=11, rol="C-999-2026")
    _activate(db)

    stats = _sync(db, [dto], full=True)

    expected = None if scenario != "unchanged" else case.id
    assert db.query(SysgalCausa).filter_by(sysgal_id=dto.sysgal_id).one().case_id == expected
    assert _reemitted(db, feed) == set()
    assert _motivos(db, feed) == {feed.id: None}
    assert stats["reemitidos"] == 0
    assert stats["reemitidos_pierde"] == 0


@pytest.mark.parametrize("change", ["gains", "loses"])
def test_feed_not_activated_reemits_nothing(db, lawyer, court, change):
    case = _case(db, lawyer, court)
    feed = _movement(db, case)
    _existing_row(db, None if change == "gains" else case.id)
    db.commit()

    stats = _sync(db, [_dto() if change == "gains" else _dto(rol="C-999-2026")], full=True)

    assert db.query(SysgalCausa).one().case_id == (case.id if change == "gains" else None)
    assert _reemitted(db, feed) == set()
    assert _motivos(db, feed) == {feed.id: None}
    assert stats["reemitidos"] == 0
    assert stats["reemitidos_pierde"] == 0
