"""S33 management's plan, station side.

S33.1 only ROLs that start with "C-" (uppercase, trimmed) belong to a search: the listing stores only
those, and no other letter is ever search work nor opened.
S33.3 each C causa of the active search is opened once and its "Texto Demanda" PDF is read right away
with that modal's fresh token (1 modal + 1 PDF), with or without a lawyer. A causa with no Texto
Demanda is marked and never blocks. The hourly ledger counts exactly the actions made.
"""

from datetime import date, datetime, timedelta

import pytest

from app.config import settings
from app.models.busqueda_publica import BusquedaPublica, BusquedaPublicaDemanda
from app.models.demanda_publica import CON_ABOGADO, CONFIRMADA, POR_CONFIRMAR, DemandaPublica
from app.scrapper.pjud import publico_fecha as pf
from app.services import pjud_busqueda_fecha as svc
from tests.services.test_busqueda_activa import (  # noqa: F401
    TEXTO,
    _activa,
    _activa_id,
    _busqueda,
    _catalogo,
    _cfg,
    _clave,
    _dem,
    _fila,
    _modales,
)
from tests.services.test_pjud_busqueda_fecha import HOY, TRIB, almacen, almacen_en_memoria  # noqa: F401
from tests.services.test_pjud_busqueda_pdf_pedido import AHORA, D24, D25, D26, PDF, Registro

DOC_1 = "FAKE.JWT.DEMANDA-1"
DOC_2 = "FAKE.JWT.DEMANDA-2"
DOC_3 = "FAKE.JWT.DEMANDA-3"


class SinDemanda(Registro):
    """The modal of ``sin`` lists no "Texto Demanda" document (no ``valorEncTxtDmda`` form)."""

    def __init__(self, *, sin=(), **kw):
        super().__init__(**kw)
        self.sin = set(sin)

    async def abrir_detalle(self, fila):
        html = await super().abrir_detalle(fila)
        if fila.rol in self.sin:
            html = html.replace('name="valorEncTxtDmda"', 'name="otroDocumento"')
        return html


class Filas(Registro):
    """PJUD's listing answer is exactly ``filas``."""

    def __init__(self, filas, **kw):
        super().__init__(**kw)
        self.rows = filas


def _fila_pjud(rol, fecha=D25):
    return pf.FilaResultado(rol=rol, fecha=fecha, caratulado="A / B", tribunal=TRIB, detalle="FAKE.JWT.LUPA")


def _otra(db, rol, b, *, estado=POR_CONFIRMAR, fecha=D25):
    """A linked row whose ROL is not in the shared FECHA table (other letters)."""
    d = DemandaPublica(rol=rol, tribunal=TRIB, caratulado="x", fecha_ingreso=fecha, litigantes=[],
                       estado_confirmacion=estado)
    db.add(d)
    db.flush()
    db.add(BusquedaPublicaDemanda(busqueda_id=b.id, demanda_id=d.id))
    db.commit()
    return d


# --- S33.1 C only ------------------------------------------------------------------------------------
@pytest.mark.parametrize("rol,esperado", [
    ("C-1001-2026", True),
    ("  C-1001-2026  ", True),
    ("c-1001-2026", False),
    ("E-967-2026", False),
    ("V-12-2026", False),
    ("C1001-2026", False),
    ("", False),
    (None, False),
])
def test_es_rol_c_accepts_only_uppercase_c_dash(rol, esperado):
    assert pf.es_rol_c(rol) is esperado


@pytest.mark.asyncio
async def test_the_listing_stores_and_counts_only_c_rows(db):
    _catalogo(db)
    b = BusquedaPublica(desde=D24, hasta=D26, tribunales=["259"], estado="pendiente")
    db.add(b)
    db.commit()
    filas = [_fila_pjud("C-1001-2026"), _fila_pjud("E-967-2026"), _fila_pjud("V-12-2026"),
             _fila_pjud("c-7-2026"), _fila_pjud("C-1002-2026")]
    await svc.procesar_busqueda(db, Filas(filas), b, hoy=HOY, ahora=AHORA)
    db.expire_all()
    assert sorted(r for (r,) in db.query(DemandaPublica.rol)) == ["C-1001-2026", "C-1002-2026"]
    b = db.get(BusquedaPublica, b.id)
    assert (b.guardadas, b.encontradas) == (2, 2)


@pytest.mark.asyncio
async def test_rows_of_other_letters_are_never_work_nor_opened(db):
    _catalogo(db)
    a = _busqueda(db, dias_atras=3)
    _otra(db, "E-967-2026", a)
    _otra(db, "c-7-2026", a)
    assert _activa_id(db) is None  # only non-C rows left: the search has no work
    b = _busqueda(db, dias_atras=1)
    _fila(db, "C-1002-2026", b)
    _otra(db, "V-12-2026", b)
    drv = Registro()
    r = await _activa(db, drv)
    assert _modales(drv) == ["modal:C-1002-2026"]
    assert r["busquedas"] == [b.id]
    assert _dem(db, "E-967-2026").estado_confirmacion == POR_CONFIRMAR
    assert _activa_id(db) is None


# --- S33.3 one pass: modal + PDF ---------------------------------------------------------------------
@pytest.mark.asyncio
async def test_one_pass_opens_each_causa_once_and_reads_its_pdf_with_that_token(db):
    _catalogo(db)
    a = _busqueda(db)
    _fila(db, "C-1002-2026", a)
    _fila(db, "C-1003-2026", a)
    drv = Registro(fresco="FRESH")
    r = await _activa(db, drv)
    assert drv.eventos == ["buscar:259:25-25",
                           "modal:C-1002-2026", "pdf:FRESH.JWT.DEMANDA-2",
                           "modal:C-1003-2026", "pdf:FRESH.JWT.DEMANDA-3"]
    for rol in ("C-1002-2026", "C-1003-2026"):
        d = _dem(db, rol)
        assert d.estado_confirmacion == CONFIRMADA
        assert any(p["rol"] == "DDO." and p["rut"] for p in d.partes_rut)  # the abogado result is stored
        assert d.pdf_storage_key == _clave(d) and almacen().objetos[_clave(d)] == PDF
        assert d.texto_demanda == TEXTO and d.monto == 2000000
    assert (r["confirmadas"], r["pdfs"], r["fallos"]) == (2, 2, 0)
    assert _activa_id(db) is None


@pytest.mark.asyncio
async def test_a_con_abogado_causa_gets_its_pdf_too(db):
    _catalogo(db)
    a = _busqueda(db)
    _fila(db, "C-1001-2026", a)  # its modal shows a defendant lawyer
    _fila(db, "C-1002-2026", a)
    drv = Registro()
    r = await _activa(db, drv)
    assert drv.eventos == ["buscar:259:25-26", "modal:C-1001-2026", f"pdf:{DOC_1}",
                           "modal:C-1002-2026", f"pdf:{DOC_2}"]
    d1 = _dem(db, "C-1001-2026")
    assert d1.estado_confirmacion == CON_ABOGADO
    assert d1.pdf_storage_key == _clave(d1) and almacen().objetos[_clave(d1)] == PDF
    assert not d1.partes_rut and d1.texto_demanda is None and d1.monto is None  # L27: no RUTs nor text kept
    assert (r["con_abogado"], r["pdfs"]) == (1, 2)
    assert _activa_id(db) is None


@pytest.mark.asyncio
async def test_a_con_abogado_causa_without_its_pdf_costs_one_modal_and_one_pdf(db):
    """An earlier con_abogado row (its PDF never read) is work of its search: modal + PDF, no RUTs."""
    _catalogo(db)
    a = _busqueda(db)
    d = _fila(db, "C-1001-2026", a, estado=CON_ABOGADO)
    d.partes_rut = None
    db.commit()
    drv = Registro()
    await _activa(db, drv)
    assert drv.eventos == ["buscar:259:26-26", "modal:C-1001-2026", f"pdf:{DOC_1}"]
    d = _dem(db, "C-1001-2026")
    assert d.estado_confirmacion == CON_ABOGADO and d.pdf_storage_key == _clave(d)
    assert d.partes_rut is None and d.texto_demanda is None


@pytest.mark.asyncio
async def test_a_causa_without_texto_demanda_is_marked_and_never_blocks(db):
    _catalogo(db)
    a = _busqueda(db)
    _fila(db, "C-1002-2026", a)
    _fila(db, "C-1003-2026", a)
    drv = SinDemanda(sin=("C-1002-2026",))
    r = await _activa(db, drv)
    assert drv.eventos == ["buscar:259:25-25", "modal:C-1002-2026", "modal:C-1003-2026", f"pdf:{DOC_3}"]
    d2 = _dem(db, "C-1002-2026")
    assert d2.estado_confirmacion == CONFIRMADA
    assert (d2.pdf_storage_key, d2.pdf_intentos, d2.pdf_reintento_at) == ("", 0, None)  # marked, no backoff
    assert r["sin_texto_demanda"] == 1 and r["fallos"] == 0
    assert _activa_id(db, AHORA + timedelta(days=30)) is None  # never work again
    drv2 = Registro()
    await _activa(db, drv2, ahora=AHORA + timedelta(days=30))
    assert drv2.eventos == []


@pytest.mark.asyncio
async def test_preserve_an_unreadable_pdf_backs_off_and_is_retried_with_one_modal_and_one_pdf(db):
    _catalogo(db)
    a = _busqueda(db)
    _fila(db, "C-1002-2026", a)
    r = await _activa(db, Registro(pdf=b"not a pdf"))
    d = _dem(db, "C-1002-2026")
    assert d.estado_confirmacion == CONFIRMADA and d.pdf_storage_key is None
    assert (d.pdf_intentos, d.pdf_reintento_at) == (1, AHORA + svc.PDF_AUTO_ESPERA)
    assert r["fallos"] == 1
    assert _activa_id(db, AHORA + timedelta(minutes=30)) is None
    drv = Registro()
    await _activa(db, drv, ahora=AHORA + svc.PDF_AUTO_ESPERA)
    assert drv.eventos == ["buscar:259:25-25", "modal:C-1002-2026", f"pdf:{DOC_2}"]
    assert _dem(db, "C-1002-2026").pdf_storage_key == _clave(d)


# --- S33.3 the hourly ledger --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_the_ledger_counts_exactly_the_searches_modals_and_pdfs(db):
    _catalogo(db)
    a = _busqueda(db)
    for rol in ("C-1001-2026", "C-1002-2026", "C-1003-2026"):
        _fila(db, rol, a)
    drv = Registro()
    await _activa(db, drv)
    assert [e.split(":")[0] for e in drv.eventos] == ["buscar", "modal", "pdf", "modal", "pdf", "modal", "pdf"]
    assert svc.acciones_usadas_hora(db, AHORA) == 7
    assert svc.detalles_usados_hoy(db, HOY) == 3  # the daily cap counts modals only


@pytest.mark.asyncio
async def test_the_hourly_budget_stops_before_a_modal_and_never_splits_a_pass(db, monkeypatch):
    monkeypatch.setattr(settings, "PUBLICO_MAX_ACCIONES_HORA", 3)
    _catalogo(db)
    a = _busqueda(db)
    _fila(db, "C-1002-2026", a)
    _fila(db, "C-1003-2026", a)
    drv = Registro()
    r = await _activa(db, drv)
    assert r.get("tope_hora") is True
    assert drv.eventos == ["buscar:259:25-25", "modal:C-1002-2026", f"pdf:{DOC_2}"]
    assert svc.acciones_usadas_hora(db, AHORA) == 3
    later = AHORA + timedelta(hours=1)
    drv2 = Registro()
    await _activa(db, drv2, ahora=later)
    assert drv2.eventos == ["buscar:259:25-25", "modal:C-1003-2026", f"pdf:{DOC_3}"]
    assert svc.acciones_usadas_hora(db, later) == 3


# --- PRESERVE -----------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_preserve_a_manual_request_of_another_search_goes_first(db):
    _catalogo(db)
    a = _busqueda(db, dias_atras=3)
    b = _busqueda(db, dias_atras=1)
    _fila(db, "C-1002-2026", a)
    _fila(db, "C-1003-2026", b, estado=CONFIRMADA, pedido=datetime(2026, 11, 27, 10, 0))
    drv = Registro()
    await _activa(db, drv)
    assert drv.eventos == ["buscar:259:25-25", "modal:C-1003-2026", f"pdf:{DOC_3}",
                           "modal:C-1002-2026", f"pdf:{DOC_2}"]
    d3 = _dem(db, "C-1003-2026")
    assert (d3.pdf_storage_key, d3.pdf_solicitado_at) == (_clave(d3), None)


@pytest.mark.asyncio
async def test_preserve_the_explicit_choice_wins_and_the_next_search_follows(db):
    _catalogo(db)
    vieja = _busqueda(db, dias_atras=5)
    elegida = _busqueda(db, dias_atras=1, elegida=AHORA - timedelta(minutes=5))
    _fila(db, "C-1002-2026", vieja)
    _fila(db, "C-1001-2026", elegida)
    assert _activa_id(db) == elegida.id
    drv = Registro()
    r = await _activa(db, drv)
    assert _modales(drv) == ["modal:C-1001-2026", "modal:C-1002-2026"]
    assert r["busquedas"] == [elegida.id, vieja.id]


@pytest.mark.asyncio
async def test_preserve_the_switch_at_zero_opens_the_modal_only(db):
    from app.services import app_settings

    app_settings.set_int(db, app_settings.KEY_DEMANDAS_PDF_AUTOMATICO, 0)
    db.commit()
    _catalogo(db)
    a = _busqueda(db)
    _fila(db, "C-1001-2026", a)
    _fila(db, "C-1002-2026", a)
    drv = Registro()
    await _activa(db, drv)
    assert drv.eventos == ["buscar:259:25-26", "modal:C-1001-2026", "modal:C-1002-2026"]
    assert _activa_id(db) is None
    d1 = _dem(db, "C-1001-2026")
    assert d1.estado_confirmacion == CON_ABOGADO and d1.pdf_storage_key is None  # read once switched on


def test_preserve_the_date_range_stays_one_month():
    from app.api.v1.publico_demandas import MAX_DIAS

    assert MAX_DIAS == 31
    assert date(2026, 1, 31) - date(2026, 1, 1) == timedelta(days=MAX_DIAS - 1)
