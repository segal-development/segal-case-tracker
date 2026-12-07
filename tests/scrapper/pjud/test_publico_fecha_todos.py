"""estacion-resiliencia S3.3: driver single search (corte "Todos", no tribunal) and PDF read from the PJUD page."""

import asyncio

import pytest

from app.scrapper.pjud import publico_fecha as pf
from tests.scrapper.pjud.test_publico_fecha_driver import D
from tests.scrapper.pjud.test_publico_fecha_robusto import Page, _driver


class Opciones(Page):
    def __init__(self, opciones, **kw):
        super().__init__(**kw)
        self.opciones = opciones

    async def eval_on_selector_all(self, sel, js):
        assert sel == "#fecTribunal option"
        return list(self.opciones)


async def test_buscar_todos_selects_corte_todos_and_the_todos_tribunal_option():
    page = Opciones([("", "Seleccione"), ("0", "Todos"), ("259", "1º Juzgado")])
    filas = await _driver(page).buscar_todos(D, D)
    assert filas and all(isinstance(f, pf.FilaResultado) for f in filas)
    assert [c[2] for c in page.of("select_option", "#corteFec")] == ["0"]
    assert [c[2] for c in page.of("select_option", "#fecTribunal")] == ["0"]
    assert page.of("click", "#btnConConsultaFec")


async def test_buscar_todos_prefers_the_option_labelled_todos():
    page = Opciones([("0", "Seleccione tribunal"), ("", "Todos los tribunales"), ("259", "1º")])
    await _driver(page).buscar_todos(D, D)
    assert [c[2] for c in page.of("select_option", "#fecTribunal")] == [""]


async def test_buscar_todos_falls_back_to_the_empty_option():
    page = Opciones([("", "Seleccione"), ("259", "1º")])
    await _driver(page).buscar_todos(D, D)
    assert [c[2] for c in page.of("select_option", "#fecTribunal")] == [""]


async def test_buscar_todos_without_a_todos_option_raises_before_clicking():
    page = Opciones([("259", "1º"), ("260", "2º")])
    with pytest.raises(RuntimeError, match="Todos"):
        await _driver(page).buscar_todos(D, D)
    assert not page.of("click", "#btnConConsultaFec")


async def test_buscar_todos_validation_popup_is_a_rejection():
    page = Opciones([("0", "Todos")], popup="Debe seleccionar un tribunal")
    with pytest.raises(RuntimeError, match="PJUD rejected the search: Debe seleccionar un tribunal"):
        await asyncio.wait_for(_driver(page).buscar_todos(D, D), timeout=5)


async def test_buscar_todos_recovers_a_lost_consulta_context_once():
    page = Opciones([("0", "Todos")], fail_open=1)
    filas = await _driver(page, ready=False).buscar_todos(D, D)
    assert filas and len(page.of("goto")) == 2 and len(page.of("click", "#btnConConsultaFec")) == 1


async def test_buscar_with_a_tribunal_still_selects_that_tribunal():
    page = Opciones([("0", "Todos"), ("259", "1º")])
    await _driver(page).buscar("0", "259", D, D)
    assert [c[2] for c in page.of("select_option", "#fecTribunal")] == ["259"]


# --- S3.2: the backfill reads PDFs on a fresh page, so it must stand on the PJUD origin first ----
async def test_descargar_demanda_opens_the_pjud_page_first_when_not_ready():
    page = Page()
    drv = _driver(page, ready=False)
    assert await drv.descargar_demanda("tok") is None  # fake fetch answers nothing
    goto = next(i for i, c in enumerate(page.calls) if c[0] == "goto")
    fetch = next(i for i, c in enumerate(page.calls) if c[0] == "evaluate" and "valorEncTxtDmda" in c[1])
    assert goto < fetch and page.limiter_calls.count("document") == 1


async def test_descargar_demanda_does_not_reload_a_ready_page():
    page = Page()
    await _driver(page, ready=True).descargar_demanda("tok")
    assert not page.of("goto")
