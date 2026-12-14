"""Verifier probes (odd/tasks/consulta-por-tribunal.md, S1/S2): row choice and the
detail guard of the consulta, through the scraper's own helpers. No network."""

import pytest

from app.scrapper.pjud.base import PJUDCase, PJUDCaseDetail
from app.scrapper.pjud.civil import CivilScraper
from app.scrapper.pjud.exceptions import ConsultaTribunalMismatch

ROL = "C-10221-2026"


def _row(token: str, tribunal: str) -> str:
    return (
        f"<tr><td><a onClick=\"detalleCausaCivil('{token}');\">x</a></td>"
        f"<td>{ROL}</td><td>01/12/2026</td><td>A/B</td><td>{tribunal}</td></tr>"
    )


def _html(*rows: str) -> str:
    return "<table>" + "".join(rows) + "</table>"


THREE = _html(
    _row("J17", "17º Juzgado Civil de Santiago"),
    _row("J15", "15º Juzgado Civil de Santiago"),
    _row("J19", "19º Juzgado Civil de Santiago"),
)


@pytest.fixture
def sc():
    return CivilScraper(headless=True)


def test_three_rows_target_with_degree_sign_picks_its_row(sc):
    assert sc._consulta_token_for_court(THREE, ROL, "15° Juzgado Civil de Santiago") == "J15"


def test_two_rows_normalizing_to_the_target_are_ambiguous(sc):
    html = _html(_row("A", "15º Juzgado Civil de Santiago"), _row("B", "15 Juzgado Civil de Santiago"))

    assert sc._consulta_token_for_court(html, ROL, "15º Juzgado Civil de Santiago") is None


def test_single_row_of_the_wrong_court_is_not_opened(sc):
    html = _html(_row("J17", "17º Juzgado Civil de Santiago"))

    assert sc._consulta_token_for_court(html, ROL, "15º Juzgado Civil de Santiago") is None


@pytest.mark.parametrize("name", ["", None])
def test_no_court_name_with_several_rows_is_none(sc, name):
    assert sc._consulta_token_for_court(THREE, ROL, name) is None


@pytest.mark.parametrize(
    "row_name, court_name",
    [
        ("Juzgado de Letras de Pucón", "Juzgado de Letras de Pucon"),
        ("Juzgado de Letras y Garantía de Peñaflor", "Juzgado de Letras y Garantia de Penaflor"),
    ],
)
def test_accents_and_enye_normalize_to_a_match(sc, row_name, court_name):
    assert sc._consulta_token_for_court(_html(_row("T", row_name)), ROL, court_name) == "T"


def test_ordinal_prefix_is_part_of_the_name(sc):
    html = _html(_row("T", "1º Juzgado de Letras de Colina"))

    assert sc._consulta_token_for_court(html, ROL, "Juzgado de Letras de Colina") is None


def _detail(tribunal: str) -> PJUDCaseDetail:
    return PJUDCaseDetail(case=PJUDCase(rol=ROL, tribunal=tribunal, caratulado="A/B", fecha_ingreso="01/12/2026"))


@pytest.mark.parametrize("found", ["", "17º Juzgado Civil de Santiago"])
def test_detail_guard_rejects_empty_or_other_tribunal(found):
    with pytest.raises(ConsultaTribunalMismatch):
        CivilScraper._check_detail_tribunal(ROL, _detail(found), "15º Juzgado Civil de Santiago")


def test_detail_guard_accepts_the_same_tribunal_spelled_differently():
    CivilScraper._check_detail_tribunal(
        ROL, _detail("15° JUZGADO CIVIL DE SANTIAGO "), "15º Juzgado Civil de Santiago"
    )
