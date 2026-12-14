"""S1 (odd/tasks/consulta-por-tribunal.md): the Sysgal incorporation fetchers forward the
queue's court (pjud_tribunal code + name) to consulta_by_rol. Fake scraper/session, no PJUD."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.workers import sync_scheduler as ss

T15 = "15º Juzgado Civil de Santiago"


def _scraper():
    sc = MagicMock()
    sc._browser = object()  # already started
    sc.consulta_by_rol = AsyncMock(return_value="detalle")
    return sc


def _lawyer_consulta(sc, session):
    store = MagicMock(get_session_by_lawyer=AsyncMock(return_value=session))
    lawyer = SimpleNamespace(id=1, rut="11111111-1", preferred_auth_method="captcha")
    c = ss._LawyerSessionConsulta(lawyer, store, MagicMock())
    c._scraper = sc
    return c


def _firm_consulta(sc, session):
    c = ss._FirmConsulta(("11111111-1", "x"))
    c._scraper, c._session = sc, session
    return c


@pytest.mark.asyncio
@pytest.mark.parametrize("make", [_lawyer_consulta, _firm_consulta])
async def test_known_tribunal_and_court_name_are_forwarded(make):
    sc, session = _scraper(), object()

    assert await make(sc, session).fetch("C-10221-2026", 90, tribunal=15, court_name=T15) == "detalle"

    sc.consulta_by_rol.assert_awaited_once_with(
        session, "C-10221-2026", "90", tribunal="15", court_name=T15
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("make", [_lawyer_consulta, _firm_consulta])
async def test_unknown_tribunal_searches_all_with_the_court_name(make):
    sc, session = _scraper(), object()

    await make(sc, session).fetch("C-10221-2026", 90, tribunal=None, court_name=T15)

    sc.consulta_by_rol.assert_awaited_once_with(
        session, "C-10221-2026", "90", tribunal="0", court_name=T15
    )
