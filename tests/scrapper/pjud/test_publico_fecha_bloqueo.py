"""estacion-resiliencia S1 on the T2 paths: a PJUD block on the search response or the PDF
read must raise PJUDBlockedError (verifier advisory 1), never look like "no rows" / "no PDF"."""

import base64

import pytest

from app.scrapper.pjud.exceptions import PJUDBlockedError
from tests.scrapper.pjud.test_publico_fecha_driver import D, FakePage
from tests.scrapper.pjud.test_publico_fecha_driver import _driver as _driver_busqueda
from tests.scrapper.pjud.test_publico_fecha_robusto import Page
from tests.scrapper.pjud.test_publico_fecha_robusto import _driver as _driver_pdf

RECHAZO = (
    "<html><head><title>Request Rejected</title></head><body>La URL solicitada ha sido "
    "rechazada. Por favor consulte con su administrador.<br>Su numero de soporte es: 123456"
    "</body></html>"
)


class _RespRechazo:
    url = "https://oficinajudicialvirtual.pjud.cl/ADIR_871/civil/consultaFechaCivil.php"

    async def text(self):
        return RECHAZO


class PaginaBusquedaBloqueada(FakePage):
    async def click(self, sel):
        self.calls.append(("click", sel))
        if sel == "#btnConConsultaFec" and self.pending is not None:
            self.pending.set_result(_RespRechazo())


class PaginaPdfBloqueada(Page):
    async def evaluate(self, js, arg=None):
        if "valorEncTxtDmda" in js:
            self.calls.append(("evaluate", js))
            chunk = base64.b64encode(RECHAZO.encode("latin-1")).decode()
            return {"status": 200, "ctype": "text/html", "chunks": [chunk]}
        return await super().evaluate(js, arg)


async def test_a_blocked_search_response_raises_instead_of_returning_no_rows():
    with pytest.raises(PJUDBlockedError):
        await _driver_busqueda(PaginaBusquedaBloqueada()).buscar("90", "259", D, D)


async def test_a_blocked_pdf_read_raises_instead_of_returning_no_pdf():
    with pytest.raises(PJUDBlockedError):
        await _driver_pdf(PaginaPdfBloqueada(), ready=True).descargar_demanda("tok")
