"""S21.1/S21.2: modal cleanup, wait for Buscar, page-context recovery (fake page, no browser)."""

from datetime import date

import pytest

from app.scrapper.pjud import publico_fecha as pf
from tests.scrapper.pjud.test_publico_fecha_driver import D, FakePage


class Page(FakePage):
    """FakePage with a form that can lose its consulta context."""

    def __init__(self, *, fail_open: int = 0, form_present=None, **kw):
        super().__init__(**kw)
        self.fail_open = fail_open
        self.limiter_calls: list[str] = []
        self.form_present = form_present  # iterator of bools answered to the form check

    async def evaluate(self, js, arg=None):
        self.calls.append(("evaluate", js))
        if js == "accesoConsultaCausas()" and self.fail_open > 0:
            self.fail_open -= 1
            raise RuntimeError("Page.evaluate: ReferenceError: accesoConsultaCausas is not defined")
        if self.form_present is not None and "formConsultaFec" in js and "querySelector" in js:
            return next(self.form_present)
        return None

    async def inner_html(self, sel):
        return "<div>Litigantes</div>"


def _driver(page: Page, *, ready=True):
    d = pf.PublicoFechaDriver(page, pause=(0, 0))
    d._ready = ready
    page.limiter_calls = []  # type: ignore[attr-defined]

    async def _lim(kind):
        page.limiter_calls.append(kind)

    d._limiter = _lim
    return d


def _idx(page, pred):
    return next(i for i, c in enumerate(page.calls) if pred(c))


async def test_detail_modal_is_closed_before_clicking_buscar():
    page = Page()
    await _driver(page).buscar("0", "259", D, D)
    cerrar = _idx(page, lambda c: c[0] == "evaluate" and "modalDetalleCivil" in c[1] and "modal-backdrop" in c[1])
    click = _idx(page, lambda c: c == ("click", "#btnConConsultaFec"))
    assert cerrar < click
    js = page.calls[cerrar][1]
    assert "modal-open" in js and "empty()" in js and "hide" in js


async def test_modal_is_closed_at_the_start_of_every_search():
    page = Page()
    drv = _driver(page)
    await drv.buscar("0", "259", D, D)
    await drv.buscar("0", "260", D, D)
    closes = [c for c in page.calls if c[0] == "evaluate" and "modal-backdrop" in c[1]]
    assert len(closes) == 2


async def test_waits_for_buscar_visible_and_enabled_before_clicking():
    page = Page()
    await _driver(page).buscar("0", "259", D, D)
    espera = _idx(page, lambda c: c[0] == "wait_for_function" and "btnConConsultaFec" in c[1])
    click = _idx(page, lambda c: c == ("click", "#btnConConsultaFec"))
    cerrar = _idx(page, lambda c: c[0] == "evaluate" and "modal-backdrop" in c[1])
    assert cerrar < espera < click
    js = page.calls[espera][1]
    assert "disabled" in js and "offsetParent" in js


async def test_lost_consulta_context_reloads_form_once_and_retries_the_tribunal():
    page = Page(fail_open=1)
    drv = _driver(page, ready=False)
    filas = await drv.buscar("0", "259", D, D)
    assert filas
    assert len(page.of("goto")) == 2  # first open failed, one reload
    assert len(page.of("click", "#btnConConsultaFec")) == 1
    assert page.limiter_calls.count("list") >= 3  # every attempt goes through the limiter


async def test_missing_form_triggers_the_same_recovery():
    page = Page(form_present=iter([False, True]))
    drv = _driver(page, ready=True)
    await drv.buscar("0", "259", D, D)
    assert len(page.of("goto")) == 1  # reloaded once although it started ready
    assert len(page.of("click", "#btnConConsultaFec")) == 1


async def test_recovery_failing_again_raises_without_a_third_try():
    page = Page(fail_open=5)
    drv = _driver(page, ready=False)
    with pytest.raises(RuntimeError, match="accesoConsultaCausas is not defined"):
        await drv.buscar("0", "259", D, D)
    assert len(page.of("goto")) == 2
    assert not page.of("click", "#btnConConsultaFec")


async def test_unrelated_errors_are_not_retried():
    page = Page(popup="Debe seleccionar un tribunal")
    drv = _driver(page)
    with pytest.raises(RuntimeError, match="Debe seleccionar"):
        await drv.buscar("0", "259", D, D)
    assert not page.of("goto")


async def test_recovery_reselects_the_corte_after_the_reload():
    page = Page(fail_open=1)
    drv = _driver(page, ready=False)
    drv._corte = "90"
    await drv.buscar("0", "259", D, D)
    assert [c[2] for c in page.of("select_option", "#corteFec")] == ["0"]


async def test_abrir_detalle_still_cleans_the_previous_modal():
    page = Page()
    await _driver(page).abrir_detalle(pf.FilaResultado(rol="C-1-2026", fecha=date(2026, 11, 26), caratulado="A / B", tribunal="T", detalle="tok"))
    assert any(c[0] == "evaluate" and "modal-backdrop" in c[1] for c in page.calls)
