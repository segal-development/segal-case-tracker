"""PublicoFechaDriver.buscar against a fake page (no browser, no network)."""

import asyncio
from datetime import date
from pathlib import Path

import pytest

from app.scrapper.pjud import publico_fecha as pf

FIX = Path(__file__).resolve().parents[2] / "fixtures" / "pjud_publico"
D = date(2026, 11, 26)


class _Resp:
    url = "https://oficinajudicialvirtual.pjud.cl/" + pf.CONSULTA_FECHA_PATH

    async def text(self):
        return (FIX / "resultados_fecha.html").read_text(encoding="utf-8")


class _Expect:
    def __init__(self, page, timeout):
        self.page, self.timeout = page, timeout
        self.fut = asyncio.get_event_loop().create_future()
        page.pending = self.fut

    async def __aenter__(self):
        self.page.calls.append(("expect_response", self.timeout))
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    @property
    def value(self):
        return self.fut


class FakePage:
    def __init__(self, *, popup: str | None = None, reset_tribunal_times: int = 0):
        self.calls: list[tuple] = []
        self.popup = popup
        self.reset_left = reset_tribunal_times
        self.tribunal_value = ""
        self.pending = None

    async def goto(self, *a, **k):
        self.calls.append(("goto",))

    async def evaluate(self, js, arg=None):
        self.calls.append(("evaluate", js))

    async def wait_for_selector(self, *a, **k):
        pass

    async def click(self, sel):
        self.calls.append(("click", sel))
        if sel == "#btnConConsultaFec" and self.popup is None and self.pending is not None:
            self.pending.set_result(_Resp())

    async def select_option(self, sel, value):
        self.calls.append(("select_option", sel, value))
        if sel == "#fecTribunal":
            if self.reset_left > 0:
                self.reset_left -= 1
                self.tribunal_value = ""  # the corte reload wiped the choice
            else:
                self.tribunal_value = value

    async def input_value(self, sel):
        assert sel == "#fecTribunal"
        return self.tribunal_value

    async def wait_for_function(self, js, timeout=None):
        self.calls.append(("wait_for_function", js))

    async def eval_on_selector_all(self, sel, js):
        return [("0", "x"), ("259", "t")]

    async def is_visible(self, sel):
        return self.popup is not None

    async def inner_text(self, sel):
        return self.popup or ""

    def expect_response(self, pred, timeout=None):
        return _Expect(self, timeout)

    def of(self, name, sel=None):
        return [c for c in self.calls if c[0] == name and (sel is None or c[1] == sel)]


def _driver(page):
    d = pf.PublicoFechaDriver(page, pause=(0, 0))
    d._ready = True

    async def _noop(kind):
        return None

    d._limiter = _noop
    return d


async def test_same_corte_is_not_reselected_between_searches():
    page = FakePage()
    drv = _driver(page)
    await drv.buscar("90", "259", D, D)
    await drv.buscar("90", "260", D, D)
    assert len(page.of("select_option", "#corteFec")) == 1  # only the first search picked the corte
    assert [c[2] for c in page.of("select_option", "#fecTribunal")] == ["259", "260"]


async def test_corte_selected_by_listar_is_not_reselected_by_buscar():
    page = FakePage()
    drv = _driver(page)

    async def _eval_all(*a, **k):
        return [("0", "x"), ("259", "t")]

    page.eval_on_selector_all = _eval_all
    await drv.listar_tribunales("90")
    await drv.buscar("90", "259", D, D)
    assert len(page.of("select_option", "#corteFec")) == 1


async def test_corte_change_clears_tribunal_options_then_selects_then_waits():
    page = FakePage()
    drv = _driver(page)
    await drv.buscar("90", "259", D, D)
    page.calls.clear()
    await drv.buscar("91", "300", D, D)
    names = [c[0] + (":" + c[1] if c[0] == "select_option" else "") for c in page.calls]
    clear = next(i for i, c in enumerate(page.calls) if c[0] == "evaluate" and "innerHTML" in c[1])
    corte = names.index("select_option:#corteFec")
    wait = names.index("wait_for_function")
    trib = names.index("select_option:#fecTribunal")
    assert clear < corte < wait < trib


async def test_tribunal_reset_by_reload_is_reselected_once():
    page = FakePage(reset_tribunal_times=1)
    drv = _driver(page)
    filas = await drv.buscar("90", "259", D, D)
    assert len(page.of("select_option", "#fecTribunal")) == 2
    assert page.of("click", "#btnConConsultaFec")
    assert filas  # parsed the response


async def test_tribunal_that_never_sticks_raises_before_clicking_buscar():
    page = FakePage(reset_tribunal_times=5)
    drv = _driver(page)
    with pytest.raises(RuntimeError, match="259"):
        await drv.buscar("90", "259", D, D)
    assert not page.of("click", "#btnConConsultaFec")


async def test_wait_for_response_is_bounded():
    page = FakePage()
    await _driver(page).buscar("90", "259", D, D)
    (_, timeout), = page.of("expect_response")
    assert timeout == pf.BUSCAR_TIMEOUT_MS <= 30000


async def test_validation_popup_raises_immediately_with_its_text():
    page = FakePage(popup="Debe seleccionar un tribunal")
    drv = _driver(page)
    with pytest.raises(RuntimeError, match="Debe seleccionar un tribunal"):
        await asyncio.wait_for(drv.buscar("90", "259", D, D), timeout=5)
