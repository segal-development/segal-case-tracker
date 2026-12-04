"""S1: the scraper raises PJUDBlockedError wherever it can see the F5 rejection page."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.scrapper.pjud import publico_fecha as pf
from app.scrapper.pjud.civil import CivilScraper
from app.scrapper.pjud.exceptions import PJUDBlockedError
from app.services import pjud_bloqueo
from tests.scrapper.pjud.test_publico_fecha_driver import FakePage

REJECTION = (
    "<html><body>La URL solicitada ha sido rechazada. Su numero de soporte es: 777</body></html>"
)


@pytest.fixture(autouse=True)
def _clean_marker():
    pjud_bloqueo.consumir_rechazo()
    yield
    pjud_bloqueo.consumir_rechazo()


def _page(content: str, url: str = "https://oficinajudicialvirtual.pjud.cl/indexN.php"):
    page = AsyncMock()
    page.url = url
    page.evaluate = AsyncMock(return_value=False)
    page.content = AsyncMock(return_value=content)
    return page


async def test_session_restore_raises_without_reloading_the_index():
    page = _page(REJECTION)
    sleep = AsyncMock()
    with patch("app.scrapper.pjud.base.asyncio.sleep", sleep):
        with pytest.raises(PJUDBlockedError):
            await CivilScraper(headless=True)._ensure_panel_loaded(page)
    sleep.assert_not_called()
    page.goto.assert_not_called()
    assert pjud_bloqueo.consumir_rechazo() is True


async def test_login_raises_before_asking_for_a_captcha_token():
    scraper = CivilScraper(headless=True)
    page = _page(REJECTION, url="https://oficinajudicialvirtual.pjud.cl/home/")
    scraper._get_page = AsyncMock(return_value=page)
    scraper._generate_recaptcha_token = AsyncMock(return_value="tok")
    with pytest.raises(PJUDBlockedError):
        await scraper.login_with_segunda_clave("1-9", "x")
    scraper._generate_recaptcha_token.assert_not_called()


def test_detail_fragment_raises():
    with pytest.raises(PJUDBlockedError):
        CivilScraper._raise_for_small_detail_modal(REJECTION, "https://x/detalle")
    assert pjud_bloqueo.consumir_rechazo() is True


async def test_document_download_raises_on_the_rejection_body():
    scraper = CivilScraper(headless=True)
    body = REJECTION.encode()
    page = _page("")
    page.evaluate = AsyncMock(return_value={"data": list(body), "size": len(body)})
    scraper._get_page = AsyncMock(return_value=page)
    doc = MagicMock(url_type="docuS", token="t")
    with pytest.raises(PJUDBlockedError):
        await scraper.download_document(MagicMock(), doc)


async def test_generic_document_download_raises_on_the_html_rejection_body():
    scraper = CivilScraper(headless=True)
    page = _page("")
    page.evaluate = AsyncMock(
        return_value={"expired": True, "status": 200, "ct": "text/html", "body": REJECTION}
    )
    scraper._get_page = AsyncMock(return_value=page)
    with pytest.raises(PJUDBlockedError):
        await scraper.download_document_generic(MagicMock(), "documentos/docuS.php", "resolution", "t")


class _RejectedForm(FakePage):
    async def content(self):
        return REJECTION


async def test_public_form_open_raises_before_touching_the_form():
    page = _RejectedForm()
    driver = pf.PublicoFechaDriver(page, pause=(0, 0))
    driver._limiter = AsyncMock()
    with pytest.raises(PJUDBlockedError):
        await driver._open_form()
    assert not any(c[0] == "evaluate" for c in page.calls)
    assert driver._ready is False


async def test_public_form_open_still_works_on_a_normal_page():
    class Ok(FakePage):
        async def content(self):
            return "<html>Consulta causas</html>"

    page = Ok()
    driver = pf.PublicoFechaDriver(page, pause=(0, 0))
    driver._limiter = AsyncMock()
    await driver._open_form()
    assert driver._ready is True
