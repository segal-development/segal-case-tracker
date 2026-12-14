"""S1/S2 (odd/tasks/consulta-por-tribunal.md) in sync_via_consulta.

The case's court travels to the consulta (pjud_tribunal + name) and a detail of
another tribunal (ConsultaTribunalMismatch) is "not found": nothing persisted.
The scraper is a fake; no PJUD request is made.
"""
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.database import Base
from app.models.case import Case
from app.models.case_litigante import CaseLitigante
from app.models.court import Court
from app.models.document import Document
from app.models.lawyer import Lawyer
from app.models.movement import Movement
from app.scrapper.pjud.exceptions import ConsultaTribunalMismatch
from app.services.sync_service import SyncService, sync_via_consulta

ROL = "C-10221-2026"
T15 = "15º Juzgado Civil de Santiago"
T17 = "17º Juzgado Civil de Santiago"


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine)()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _seed(db, pjud_tribunal):
    lawyer = Lawyer(rut="11111111-1", name="Test Lawyer", is_active=True)
    court = Court(code="C15", name=T15, region="RM", type="civil", pjud_corte=90,
                  pjud_tribunal=pjud_tribunal)
    db.add_all([lawyer, court])
    db.flush()
    case = Case(lawyer_id=lawyer.id, court_id=court.id, rol=ROL, competencia="civil",
                status="active", plaintiff="CAR S.A.", defendant="LARA",
                created_at=datetime.utcnow(), updated_at=datetime.utcnow())
    db.add(case)
    db.commit()
    db.refresh(case)
    return lawyer, case


@pytest.mark.asyncio
async def test_known_pjud_tribunal_and_court_name_reach_the_consulta(db):
    lawyer, case = _seed(db, pjud_tribunal=15)
    scraper = MagicMock(consulta_by_rol=AsyncMock(return_value=None))
    session = MagicMock()

    await sync_via_consulta(db, lawyer, scraper, session, [case])

    scraper.consulta_by_rol.assert_awaited_once_with(
        session, ROL, "90", tribunal="15", court_name=T15
    )


@pytest.mark.asyncio
async def test_unknown_pjud_tribunal_searches_all_but_sends_the_court_name(db):
    lawyer, case = _seed(db, pjud_tribunal=None)
    scraper = MagicMock(consulta_by_rol=AsyncMock(return_value=None))
    session = MagicMock()

    await sync_via_consulta(db, lawyer, scraper, session, [case])

    scraper.consulta_by_rol.assert_awaited_once_with(
        session, ROL, "90", tribunal="0", court_name=T15
    )


@pytest.mark.asyncio
async def test_tribunal_mismatch_is_not_found_and_persists_nothing(db):
    lawyer, case = _seed(db, pjud_tribunal=None)
    scraper = MagicMock(
        consulta_by_rol=AsyncMock(side_effect=ConsultaTribunalMismatch(ROL, T15, T17))
    )

    with patch.object(SyncService, "sync_movements") as sync_movements:
        created, alerts, reserved, errors = await sync_via_consulta(
            db, lawyer, scraper, MagicMock(), [case]
        )

    assert (created, alerts, reserved, errors) == (0, 0, 1, 0)
    sync_movements.assert_not_called()
    db.refresh(case)
    assert case.consulta_reserved is True  # same path as "not in the consulta"
    assert case.last_detail_checked_at is None
    assert db.query(Movement).count() == 0
    assert db.query(CaseLitigante).count() == 0
    assert db.query(Document).count() == 0
