"""S10: when a Sysgal causa gains its link to a case, the sync re-emits that case's feed movements.

Re-emit = ``Movement.actualizado_at`` moves to now, so ``cursor=actualizado`` serves the movement again.
Only feed movements (not historial, stored at/after ``sysgal_feed_desde``) of the newly linked case
and its cuaderno siblings (same ROL and court) are re-emitted. Sysgal is a fake client.
"""

from datetime import datetime
from typing import cast

import pytest

from app.models.case import Case
from app.models.court import Court
from app.models.lawyer import Lawyer
from app.models.movement import Movement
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
    assert stats["reemitidos"] == 1


def test_relink_from_another_case_reemits_the_new_case_only(db, lawyer, court):
    old = _case(db, lawyer, court, rol="C-300-2026")
    case = _case(db, lawyer, court)
    old_mov = _movement(db, old)
    new_mov = _movement(db, case)
    _existing_row(db, old.id)  # X -> Y: Sysgal now reports the ROL of the other case
    _activate(db)

    stats = _sync(db, [_dto()], full=True)

    assert db.query(SysgalCausa).one().case_id == case.id
    assert _reemitted(db, old_mov, new_mov) == {new_mov.id}
    assert stats["reemitidos"] == 1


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
    assert stats["reemitidos"] == 1


@pytest.mark.parametrize("scenario", ["unchanged", "becomes-null", "new-row-without-match"])
def test_no_reemission_without_a_newly_gained_link(db, lawyer, court, scenario):
    case = _case(db, lawyer, court)
    feed = _movement(db, case)
    if scenario == "unchanged":
        _existing_row(db, case.id)
        dto = _dto()
    elif scenario == "becomes-null":
        _existing_row(db, case.id)
        dto = _dto(rol="C-999-2026")  # Sysgal corrected the ROL: no case matches any more
    else:
        dto = _dto(sid=11, rol="C-999-2026")
    _activate(db)

    stats = _sync(db, [dto], full=True)

    expected = None if scenario != "unchanged" else case.id
    assert db.query(SysgalCausa).filter_by(sysgal_id=dto.sysgal_id).one().case_id == expected
    assert _reemitted(db, feed) == set()
    assert stats["reemitidos"] == 0


def test_feed_not_activated_reemits_nothing(db, lawyer, court):
    case = _case(db, lawyer, court)
    feed = _movement(db, case)
    _existing_row(db, None)
    db.commit()

    stats = _sync(db, [_dto()], full=True)

    assert db.query(SysgalCausa).one().case_id == case.id
    assert _reemitted(db, feed) == set()
    assert stats["reemitidos"] == 0
