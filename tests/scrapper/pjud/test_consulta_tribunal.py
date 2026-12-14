"""S1/S2 (odd/tasks/consulta-por-tribunal.md): consulta_by_rol fetches the case
of the EXPECTED tribunal, never the first row of a ROL shared by several courts.

On 14/12/2026 C-10221-2026 of the 15º Juzgado Civil de Santiago got the parties
of C-10221-2026 of the 17º: the search posted conTribunal=0 and opened the first
``detalleCausaCivil`` token. No network: the page is an AsyncMock.
"""
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.scrapper.pjud.base import PJUDCase, PJUDCaseDetail
from app.scrapper.pjud.civil import CivilScraper
from app.scrapper.pjud.exceptions import ConsultaTribunalMismatch

_INDEX_URL = "https://oficinajudicialvirtual.pjud.cl/indexN.php"
ROL = "C-10221-2026"
T15 = "15º Juzgado Civil de Santiago"
T17 = "17º Juzgado Civil de Santiago"
T19 = "19º Juzgado Civil de Santiago"


def _row(token: str, tribunal: str, caratulado: str) -> str:
    # Shape documented in docs/PJUD_API_MAP.md (consultaRitCivil.php response).
    return (
        "<tr>"
        f"<td align=\"center\"><a onClick=\"detalleCausaCivil('{token}');\"><i class=\"fa fa-search\"></i></a></td>"
        f"<td nowrap>{ROL}</td><td>01/12/2026</td><td>{caratulado}</td>"
        f"<td nowrap>{tribunal}</td>"
        "</tr>"
    )


def _search_html(*rows: str) -> str:
    return (
        "<table><thead><tr><th>Causa</th><th>Rol</th><th>Fecha</th><th>Caratulado</th>"
        "<th>Tribunal</th></tr></thead><tbody>" + "".join(rows) + "</tbody></table>"
    )


THREE_ROWS = _search_html(
    _row("JWT17", T17, "PROMOTORA CMR FALABELLA/BALLADARES"),
    _row("JWT15", T15, "CAR S.A./LARA"),
    _row("JWT19", T19, "BANCO/OTRO"),
)


def _detail(tribunal: str) -> PJUDCaseDetail:
    return PJUDCaseDetail(
        case=PJUDCase(rol=ROL, tribunal=tribunal, caratulado="CAR S.A./LARA", fecha_ingreso="01/12/2026")
    )


def _scraper(monkeypatch, search_html, detail=None):
    sc = CivilScraper(headless=True)
    page = AsyncMock()
    page.url = _INDEX_URL  # already on indexN.php -> no goto
    # consultaUnificada, search, detalleCausaCivil, read modal, selCuaderno values
    page.evaluate = AsyncMock(side_effect=["", search_html, "", "<div>modal</div>", ["c1"]])
    monkeypatch.setattr(sc, "_get_page", AsyncMock(return_value=page))
    monkeypatch.setattr("app.scrapper.pjud.civil.asyncio.sleep", AsyncMock())
    parse = MagicMock(return_value=detail or _detail(T15))
    monkeypatch.setattr(sc, "_parse_case_detail_html", parse)
    return sc, page, parse


def _scripts(page) -> list:
    return [c.args[0] for c in page.evaluate.await_args_list if c.args and isinstance(c.args[0], str)]


def _opened(page) -> list:
    return [s for s in _scripts(page) if s.startswith("detalleCausaCivil(")]


async def test_known_pjud_tribunal_is_posted_in_the_search_form(monkeypatch):
    sc, page, parse = _scraper(monkeypatch, _search_html(_row("JWT15", T15, "CAR S.A./LARA")))

    result = await sc.consulta_by_rol(MagicMock(), ROL, corte="90", tribunal="15", court_name=T15)

    assert result is not None
    search_js = _scripts(page)[1]
    assert "f.append('conTribunal', '15')" in search_js
    assert "f.append('conCorte', '90')" in search_js
    assert _opened(page) == ["detalleCausaCivil('JWT15')"]


async def test_unknown_tribunal_opens_only_the_row_of_the_case_court(monkeypatch):
    sc, page, parse = _scraper(monkeypatch, THREE_ROWS)

    # Court.name spelled differently from PJUD: the comparison is normalized.
    result = await sc.consulta_by_rol(
        MagicMock(), ROL, corte="90", court_name="15 JUZGADO CIVIL DE SANTIAGO"
    )

    assert result is not None
    assert "f.append('conTribunal', '0')" in _scripts(page)[1]
    assert _opened(page) == ["detalleCausaCivil('JWT15')"]
    assert parse.call_args.args[1] == "JWT15"


async def test_no_row_of_the_case_court_is_not_found_and_opens_no_modal(monkeypatch):
    sc, page, parse = _scraper(monkeypatch, THREE_ROWS)

    result = await sc.consulta_by_rol(MagicMock(), ROL, corte="90", court_name="3º Juzgado Civil de Santiago")

    assert result is None
    assert _opened(page) == []
    parse.assert_not_called()


async def test_two_rows_of_the_case_court_is_ambiguous_not_found_and_opens_no_modal(monkeypatch):
    html = _search_html(
        _row("JWT17", T17, "PROMOTORA CMR FALABELLA/BALLADARES"),
        _row("JWT15A", T15, "CAR S.A./LARA"),
        _row("JWT15B", T15, "OTRA/PARTE"),
    )
    sc, page, parse = _scraper(monkeypatch, html)

    result = await sc.consulta_by_rol(MagicMock(), ROL, corte="90", court_name=T15)

    assert result is None
    assert _opened(page) == []
    parse.assert_not_called()


async def test_several_rows_without_an_expected_court_never_guesses(monkeypatch):
    sc, page, parse = _scraper(monkeypatch, THREE_ROWS)

    assert await sc.consulta_by_rol(MagicMock(), ROL, corte="90") is None
    assert _opened(page) == []


async def test_detail_of_another_tribunal_raises_the_dedicated_mismatch_error(monkeypatch):
    # The search row said 15º but the opened modal belongs to the 17º.
    sc, _, _ = _scraper(monkeypatch, THREE_ROWS, detail=_detail(T17))
    load_more = AsyncMock()
    monkeypatch.setattr(sc, "_load_other_cuadernos", load_more)

    with pytest.raises(ConsultaTribunalMismatch) as err:
        await sc.consulta_by_rol(MagicMock(), ROL, corte="90", court_name=T15)

    assert err.value.expected == T15
    assert err.value.found == T17
    load_more.assert_not_awaited()


async def test_detail_of_the_expected_tribunal_is_returned(monkeypatch):
    detail = _detail(T15)
    sc, _, _ = _scraper(monkeypatch, THREE_ROWS, detail=detail)

    assert await sc.consulta_by_rol(MagicMock(), ROL, corte="90", court_name=T15) is detail


async def test_html_entities_in_row_and_detail_tribunal_are_decoded(monkeypatch):
    # PJUD may send "15&ordm;": the row must still match and the detail must still pass.
    html = _search_html(
        _row("JWT17", "17&ordm; Juzgado Civil de Santiago", "X/Y"),
        _row("JWT15", "15&ordm; Juzgado Civil de Santiago", "CAR S.A./LARA"),
    )
    sc, page, _ = _scraper(monkeypatch, html)
    modal = (
        f"<table><tr><td><strong>ROL:</strong> {ROL}</td></tr>"
        "<tr><td><strong>Tribunal:</strong> 15&ordm; Juzgado Civil de Santiago</td></tr></table>"
    )
    page.evaluate = AsyncMock(side_effect=["", html, "", modal, ["c1"]])
    monkeypatch.setattr(sc, "_parse_case_detail_html", CivilScraper(headless=True)._parse_case_detail_html)

    result = await sc.consulta_by_rol(MagicMock(), ROL, corte="90", court_name=T15)

    assert _opened(page) == ["detalleCausaCivil('JWT15')"]
    assert result is not None and result.case.tribunal == T15
