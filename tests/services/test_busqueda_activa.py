"""S32: one search at a time, complete.

S32.1 the station works ONE search (the active one) until it has no work left, then the next one.
S32.2 is superseded by S33.3 (T33a): each causa is opened ONCE, its abogado result stored and its PDF read
right away with that modal's token (1 modal + 1 PDF), with or without a lawyer; the event traces below
were updated from the two-phase trace (modal, modal, PDF) to the one-pass trace (modal, PDF).
S28.3 priorities, then the newest fecha de ingreso, decide the order inside each phase.
S32.3 active = the one chosen through the link, else the oldest search that still has work.
S32.4 a causa whose confirmation fails backs off (S30.4 schedule) and never blocks its search.
S32.6 the setting ``demandas_publicas_pdf_automatico`` at 0 skips the automatic PDF step entirely.
Manual "Traer PDF" requests (S29) of any search keep their priority above the active search.
"""

from datetime import datetime, timedelta

import pytest

from app.config import settings
from app.models.busqueda_publica import BusquedaPublica, BusquedaPublicaDemanda
from app.models.demanda_publica import CON_ABOGADO, CONFIRMADA, POR_CONFIRMAR, DemandaPublica
from app.models.tribunal_publico import TribunalPublico
from app.scrapper.pjud.exceptions import PJUDBlockedError
from app.services import app_settings
from app.services import pjud_busqueda_fecha as svc
from tests.services.test_pjud_busqueda_fecha import (  # noqa: F401
    HOY,
    TRIB,
    almacen,
    almacen_en_memoria,
)
from tests.services.test_pjud_busqueda_pdf_pedido import AHORA, D24, D25, D26, DOC_2, PDF, RUTS, Registro

TEXTO = "Demanda por la suma de $ 2.000.000 pesos"
DOC_1, DOC_3 = "FAKE.JWT.DEMANDA-1", "FAKE.JWT.DEMANDA-3"
LIT = [{"participante": "DDO.", "persona": "NATURAL", "nombre": "N"}]
FECHA = {"C-1001-2026": D26, "C-1002-2026": D25, "C-1003-2026": D25, "C-1004-2026": D24}


@pytest.fixture(autouse=True)
def _cfg(monkeypatch):
    monkeypatch.setattr(svc, "extraer_texto_pdf", lambda data: TEXTO if data else "")
    monkeypatch.setattr(settings, "PUBLICO_FECHA_MAX_DETALLES", 0, raising=False)
    monkeypatch.setattr(settings, "PUBLICO_PAUSA_TRIBUNAL_S", 0)
    monkeypatch.setattr(settings, "PUBLICO_PAUSA_DETALLE_S", 0)
    monkeypatch.setattr(settings, "PUBLICO_MAX_ACCIONES_HORA", 0)


def _catalogo(db):
    db.add(TribunalPublico(value="259", nombre=TRIB, actualizado_at=datetime.utcnow()))
    db.commit()


def _busqueda(db, *, dias_atras=2, elegida=None, estado="lista"):
    b = BusquedaPublica(desde=D24, hasta=D26, tribunales=["259"], estado=estado,
                        creada_at=AHORA - timedelta(days=dias_atras), activa_elegida_at=elegida)
    db.add(b)
    db.commit()
    return b


def _fila(db, rol, busqueda=None, *, estado=POR_CONFIRMAR, clave=None, pedido=None):
    confirmada = estado == CONFIRMADA
    d = DemandaPublica(rol=rol, tribunal=TRIB, caratulado="x", fecha_ingreso=FECHA[rol],
                       litigantes=LIT if confirmada else [], partes_rut=RUTS if confirmada else None,
                       pdf_storage_key=clave, estado_confirmacion=estado, pdf_solicitado_at=pedido)
    db.add(d)
    db.flush()
    if busqueda is not None:
        db.add(BusquedaPublicaDemanda(busqueda_id=busqueda.id, demanda_id=d.id))
    db.commit()
    return d


async def _activa(db, drv, ahora=AHORA):
    return await svc.trabajar_busqueda_activa(db, drv, hoy=HOY, ahora=ahora)


def _dem(db, rol):
    db.expire_all()
    return db.query(DemandaPublica).filter_by(rol=rol).one()


def _clave(d):
    return f"demandas-publicas/{d.id}.pdf"


def _modales(drv):
    return [e for e in drv.eventos if e.startswith("modal:")]


def _sin_pdf_automatico(db):
    app_settings.set_int(db, app_settings.KEY_DEMANDAS_PDF_AUTOMATICO, 0)
    db.commit()


def _activa_id(db, ahora=AHORA):
    b = svc.busqueda_activa(db, ahora)
    return b.id if b is not None else None


# --- S32.1 only the active search ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_only_the_active_search_is_worked_and_it_resumes_next_hour(db, monkeypatch):
    monkeypatch.setattr(settings, "PUBLICO_MAX_ACCIONES_HORA", 2)
    _catalogo(db)
    a = _busqueda(db, dias_atras=3)
    b = _busqueda(db, dias_atras=1)
    _fila(db, "C-1002-2026", a)
    _fila(db, "C-1003-2026", a)
    _fila(db, "C-1001-2026", b)
    drv = Registro()
    r = await _activa(db, drv)
    assert r.get("tope_hora") is True
    # S33.3: the PDF after a paid modal never blocks, so the pass is not split
    assert drv.eventos == ["buscar:259:25-25", "modal:C-1002-2026", f"pdf:{DOC_2}"]
    assert _dem(db, "C-1001-2026").estado_confirmacion == POR_CONFIRMAR  # other search untouched
    assert _dem(db, "C-1003-2026").estado_confirmacion == POR_CONFIRMAR
    assert _activa_id(db) == a.id
    later = AHORA + timedelta(hours=1)
    drv2 = Registro()
    await _activa(db, drv2, ahora=later)
    assert _modales(drv2)[0] == "modal:C-1003-2026"  # A is finished before B starts


# --- S32.3 which search is active ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_the_oldest_search_with_work_is_the_default(db):
    _catalogo(db)
    nueva = _busqueda(db, dias_atras=1)  # lower id, created later
    vieja = _busqueda(db, dias_atras=5)
    hecha = _busqueda(db, dias_atras=9)  # the oldest, but nothing left to do
    _fila(db, "C-1001-2026", nueva)
    _fila(db, "C-1002-2026", vieja)
    _fila(db, "C-1004-2026", hecha, estado=CONFIRMADA, clave="demandas-publicas/x.pdf")
    assert _activa_id(db) == vieja.id
    drv = Registro()
    await _activa(db, drv)
    assert _modales(drv) == ["modal:C-1002-2026", "modal:C-1001-2026"]  # S33.3: one modal per causa


@pytest.mark.asyncio
async def test_the_explicit_choice_wins_over_the_oldest(db):
    _catalogo(db)
    vieja = _busqueda(db, dias_atras=5)
    elegida = _busqueda(db, dias_atras=1, elegida=AHORA - timedelta(minutes=5))
    _fila(db, "C-1002-2026", vieja)
    _fila(db, "C-1001-2026", elegida)
    assert _activa_id(db) == elegida.id
    drv = Registro()
    await _activa(db, drv)
    assert _modales(drv) == ["modal:C-1001-2026", "modal:C-1002-2026"]  # S33.3: one modal per causa


@pytest.mark.asyncio
async def test_when_the_active_search_is_done_the_next_one_starts(db):
    _catalogo(db)
    a = _busqueda(db, dias_atras=3)
    b = _busqueda(db, dias_atras=1)
    hecha = _busqueda(db, dias_atras=0, elegida=AHORA)  # chosen, but finished: falls back to the oldest
    _fila(db, "C-1002-2026", a)
    _fila(db, "C-1003-2026", b)
    _fila(db, "C-1004-2026", hecha, estado=CONFIRMADA, clave="demandas-publicas/x.pdf")
    assert _activa_id(db) == a.id
    drv = Registro()
    r = await _activa(db, drv)
    assert drv.eventos == ["buscar:259:25-25", "modal:C-1002-2026", f"pdf:{DOC_2}",
                           "modal:C-1003-2026", f"pdf:{DOC_3}"]
    assert r["busquedas"] == [a.id, b.id]
    assert _activa_id(db) is None


# --- S33.3 one queue, one pass per causa (was S32.2: confirm every causa first, then the PDFs) -----
@pytest.mark.asyncio
async def test_candidates_and_missing_pdfs_share_one_queue(db, monkeypatch):
    """Was ``test_no_pdf_while_por_confirmar_rows_remain_in_the_active_search`` (S32.2 phases). S33.3: a
    confirmed causa lacking its PDF and a candidate are worked in one queue, newest fecha then id."""
    monkeypatch.setattr(settings, "PUBLICO_MAX_ACCIONES_HORA", 2)
    _catalogo(db)
    a = _busqueda(db)
    _fila(db, "C-1003-2026", a, estado=CONFIRMADA)  # confirmed earlier, no PDF yet (L37 #6)
    _fila(db, "C-1002-2026", a)  # still to confirm
    drv = Registro()
    await _activa(db, drv)
    assert drv.eventos == ["buscar:259:25-25", "modal:C-1003-2026", f"pdf:{DOC_3}"]
    assert _dem(db, "C-1003-2026").pdf_storage_key is not None
    assert _dem(db, "C-1002-2026").estado_confirmacion == POR_CONFIRMAR  # next hour


@pytest.mark.asyncio
async def test_each_causa_is_confirmed_and_its_pdf_read_in_one_pass(db):
    """Was ``test_pdfs_run_after_the_search_is_fully_confirmed`` (S32.2 phases)."""
    _catalogo(db)
    a = _busqueda(db)
    _fila(db, "C-1002-2026", a)
    _fila(db, "C-1003-2026", a)
    drv = Registro()
    r = await _activa(db, drv)
    assert drv.eventos == ["buscar:259:25-25", "modal:C-1002-2026", f"pdf:{DOC_2}",
                           "modal:C-1003-2026", f"pdf:{DOC_3}"]
    for rol in ("C-1002-2026", "C-1003-2026"):
        d = _dem(db, rol)
        assert d.estado_confirmacion == CONFIRMADA
        assert any(p["rol"] == "DDO." and p["rut"] for p in d.partes_rut)  # RUTs from the confirmation
        assert d.pdf_storage_key == _clave(d) and almacen().objetos[_clave(d)] == PDF
        assert d.texto_demanda == TEXTO and d.monto == 2000000
    assert r["confirmadas"] == 2 and r["pdfs"] == 2 and r["fallos"] == 0
    assert svc.hay_por_confirmar(db) is False and svc.hay_pdf_automatico(db, AHORA) is False


# --- S32.6 the automatic PDF switch ----------------------------------------------------------------
@pytest.mark.asyncio
async def test_the_switch_at_zero_skips_pdfs_and_the_next_search_starts(db):
    _catalogo(db)
    _sin_pdf_automatico(db)
    a = _busqueda(db, dias_atras=3)
    b = _busqueda(db, dias_atras=1)
    _fila(db, "C-1002-2026", a)
    _fila(db, "C-1003-2026", b)
    _fila(db, "C-1004-2026", None, estado=CONFIRMADA)  # linked to no search, no PDF
    drv = Registro()
    r = await _activa(db, drv)
    assert drv.eventos == ["buscar:259:25-25", "modal:C-1002-2026", "modal:C-1003-2026"]
    assert r["busquedas"] == [a.id, b.id] and r["pdfs"] == 0
    assert _activa_id(db) is None  # every causa confirmed: done
    assert svc.hay_pdf_automatico(db, AHORA) is False
    assert svc.pdf_automatico_con_presupuesto(db, HOY, AHORA) is False
    drv2 = Registro()
    r2 = await svc.descargar_pdfs_automaticos(db, drv2, hoy=HOY, ahora=AHORA)
    assert drv2.eventos == [] and r2.get("apagado") is True
    assert almacen().objetos == {}


@pytest.mark.asyncio
async def test_manual_requests_still_work_with_the_switch_at_zero(db):
    _catalogo(db)
    _sin_pdf_automatico(db)
    a = _busqueda(db)
    _fila(db, "C-1003-2026", a, estado=CONFIRMADA, pedido=datetime(2026, 11, 27, 10, 0))
    _fila(db, "C-1002-2026", a)
    drv = Registro()
    await _activa(db, drv)
    assert drv.eventos == ["buscar:259:25-25", "modal:C-1003-2026", f"pdf:{DOC_3}", "modal:C-1002-2026"]
    d3 = _dem(db, "C-1003-2026")
    assert (d3.pdf_storage_key, d3.pdf_solicitado_at) == (_clave(d3), None)
    assert _dem(db, "C-1002-2026").pdf_storage_key is None
    d4 = _fila(db, "C-1004-2026", None, estado=CONFIRMADA, pedido=datetime(2026, 11, 27, 11, 0))
    await svc.confirmar_pendientes(db, Registro(), hoy=HOY, ahora=AHORA)  # no search: the S29 queue
    d4 = _dem(db, "C-1004-2026")
    assert d4.pdf_storage_key == _clave(d4)


@pytest.mark.asyncio
async def test_a_con_abogado_causa_gets_its_pdf_but_no_text(db):
    """Was ``test_a_con_abogado_causa_gets_no_pdf``: S33.3 reads the PDF of EVERY C causa. L27 still
    holds for the rest: a con_abogado causa keeps no RUTs, text nor monto."""
    _catalogo(db)
    a = _busqueda(db)
    _fila(db, "C-1001-2026", a)  # its modal shows a defendant lawyer
    _fila(db, "C-1002-2026", a)
    drv = Registro()
    r = await _activa(db, drv)
    assert drv.eventos == ["buscar:259:25-26", "modal:C-1001-2026", f"pdf:{DOC_1}",
                           "modal:C-1002-2026", f"pdf:{DOC_2}"]
    d1 = _dem(db, "C-1001-2026")
    assert d1.estado_confirmacion == CON_ABOGADO and d1.texto_demanda is None and not d1.partes_rut
    assert almacen().objetos[_clave(d1)] == PDF
    assert r["con_abogado"] == 1 and r["pdfs"] == 2


# --- S29 above S32 ---------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_a_manual_request_of_another_search_jumps_ahead(db):
    _catalogo(db)
    a = _busqueda(db, dias_atras=3)
    b = _busqueda(db, dias_atras=1)
    _fila(db, "C-1002-2026", a)
    _fila(db, "C-1003-2026", b, estado=CONFIRMADA, pedido=datetime(2026, 11, 27, 10, 0))
    _fila(db, "C-1001-2026", b)
    assert _activa_id(db) == a.id
    drv = Registro()
    await _activa(db, drv)
    assert _modales(drv) == ["modal:C-1003-2026", "modal:C-1002-2026", "modal:C-1001-2026"]  # S33.3
    assert drv.eventos.index(f"pdf:{DOC_3}") == drv.eventos.index("modal:C-1003-2026") + 1
    d3 = _dem(db, "C-1003-2026")
    assert (d3.pdf_storage_key, d3.pdf_solicitado_at) == (_clave(d3), None)


# --- S32.4 confirmation backoff ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_a_failing_causa_backs_off_and_the_next_one_proceeds(db):
    _catalogo(db)
    a = _busqueda(db, dias_atras=3)
    b = _busqueda(db, dias_atras=1)
    _fila(db, "C-1002-2026", a)
    _fila(db, "C-1003-2026", a)
    _fila(db, "C-1001-2026", b)
    drv = Registro(fail_modal=("C-1002-2026",))
    r = await _activa(db, drv)
    # C-1002 backs off; C-1003 is confirmed and its PDF read in the same pass (S33.3); then search B
    assert _modales(drv) == ["modal:C-1002-2026", "modal:C-1003-2026", "modal:C-1001-2026"]
    d2 = _dem(db, "C-1002-2026")
    assert d2.estado_confirmacion == POR_CONFIRMAR
    assert (d2.confirmacion_intentos, d2.confirmacion_reintento_at) == (1, AHORA + svc.PDF_AUTO_ESPERA)
    assert _dem(db, "C-1003-2026").pdf_storage_key is not None
    assert r["fallos"] == 1
    assert _activa_id(db, AHORA + timedelta(minutes=30)) is None  # inside its backoff it is not work
    retry = AHORA + svc.PDF_AUTO_ESPERA
    assert _activa_id(db, retry) == a.id
    drv2 = Registro(fail_modal=("C-1002-2026",))
    await _activa(db, drv2, ahora=retry)
    d2 = _dem(db, "C-1002-2026")
    assert (d2.confirmacion_intentos, d2.confirmacion_reintento_at) == (2, retry + 2 * svc.PDF_AUTO_ESPERA)
    later = retry + 2 * svc.PDF_AUTO_ESPERA
    await _activa(db, Registro(), ahora=later)
    d2 = _dem(db, "C-1002-2026")
    assert d2.estado_confirmacion == CONFIRMADA and d2.pdf_storage_key == _clave(d2)
    assert (d2.confirmacion_intentos, d2.confirmacion_reintento_at) == (0, None)


@pytest.mark.asyncio
async def test_causas_that_always_fail_never_block_their_search(db):
    """Verifier A1 on PR #519: 3 failing causas used to brake every run before the 4th was reached."""
    _catalogo(db)
    a = _busqueda(db)
    for rol in FECHA:
        _fila(db, rol, a)
    malos = ("C-1001-2026", "C-1002-2026", "C-1003-2026")
    drv = Registro(fail_modal=malos)
    r = await _activa(db, drv)
    assert _modales(drv) == [f"modal:{x}" for x in malos] and r["fallos"] == 3
    drv2 = Registro(fail_modal=malos)
    await _activa(db, drv2)
    assert _modales(drv2) == ["modal:C-1004-2026"]
    assert _dem(db, "C-1004-2026").estado_confirmacion == CON_ABOGADO


@pytest.mark.asyncio
async def test_the_confirmation_queue_backs_off_a_failing_candidate_too(db):
    _catalogo(db)
    _fila(db, "C-1002-2026")  # not linked to any search: the S28 queue serves it
    drv = Registro(fail_modal=("C-1002-2026",))
    await svc.confirmar_pendientes(db, drv, hoy=HOY, ahora=AHORA)
    d = _dem(db, "C-1002-2026")
    assert (d.confirmacion_intentos, d.confirmacion_reintento_at) == (1, AHORA + svc.PDF_AUTO_ESPERA)
    assert svc.hay_por_confirmar(db, AHORA + timedelta(minutes=30)) is False
    assert svc.hay_por_confirmar(db, AHORA + svc.PDF_AUTO_ESPERA) is True


# --- PRESERVE ------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_preserve_a_pjud_block_propagates_without_backing_the_causa_off(db):
    _catalogo(db)
    a = _busqueda(db)
    _fila(db, "C-1002-2026", a)
    with pytest.raises(PJUDBlockedError):
        await _activa(db, Registro(pdf=PJUDBlockedError("La URL solicitada ha sido rechazada")))
    d = _dem(db, "C-1002-2026")
    assert d.estado_confirmacion == CONFIRMADA  # committed before its PDF was read
    assert (d.pdf_storage_key, d.pdf_intentos, d.pdf_reintento_at) == (None, 0, None)
    assert (d.confirmacion_intentos, d.confirmacion_reintento_at) == (0, None)
    assert _activa_id(db) == a.id


@pytest.mark.asyncio
async def test_preserve_the_daily_modal_cap_stops_the_active_search(db, monkeypatch):
    monkeypatch.setattr(settings, "PUBLICO_FECHA_MAX_DETALLES", 1, raising=False)
    _catalogo(db)
    a = _busqueda(db)
    _fila(db, "C-1002-2026", a)
    _fila(db, "C-1003-2026", a)
    drv = Registro()
    r = await _activa(db, drv)
    assert r.get("tope") is True and _modales(drv) == ["modal:C-1002-2026"]
    assert svc.busqueda_activa_con_presupuesto(db, HOY, AHORA) is False


# --- B1 (PR #524): a marked row is never work, a dropped search never ends the run --------------------
class SinLitigantes(Registro):
    """The modal of ``vacios`` comes back without a parsable Litigantes pane and without a PDF token."""

    def __init__(self, *, vacios=(), **kw):
        super().__init__(**kw)
        self.vacios = set(vacios)

    async def abrir_detalle(self, fila):
        if fila.rol in self.vacios:
            self.eventos.append(f"modal:{fila.rol}")
            return "<div></div>"
        return await super().abrir_detalle(fila)


@pytest.mark.asyncio
@pytest.mark.parametrize("estado", [CONFIRMADA, POR_CONFIRMAR])
async def test_s32_4_confirmed_row_with_empty_partes_rut_never_blocks_the_next_search(db, estado):
    """``partes_rut == []`` is a done marker (``_marcada``): the queue skips the row, so it is never work.
    The por_confirmar variant is the same marker on a candidate."""
    _catalogo(db)
    a = _busqueda(db, dias_atras=3)
    b = _busqueda(db, dias_atras=1)
    marcada = _fila(db, "C-1004-2026", a, estado=estado)
    marcada.partes_rut = []
    db.commit()
    _fila(db, "C-1002-2026", b)
    assert _activa_id(db) == b.id
    drv = Registro()
    r = await _activa(db, drv)
    assert _modales(drv) == ["modal:C-1002-2026"]  # S33.3: one modal per causa
    assert r["busquedas"] == [b.id]
    assert _activa_id(db) is None
    assert svc.busqueda_activa_con_presupuesto(db, HOY, AHORA) is False


@pytest.mark.asyncio
async def test_s32_4_state_arises_from_the_code_and_then_stalls(db):
    """A confirmed row lacking RUTs whose modal has no parsable Litigantes is written ``partes_rut=[]``
    by ``_completar_confirmada``; it must not hold the next search back. S33.3: that modal also has no
    "Texto Demanda" form, so the row is marked ``""`` at once instead of backing off (was ``(None, 1)``)."""
    _catalogo(db)
    a = _busqueda(db, dias_atras=3)
    d = _fila(db, "C-1004-2026", a, estado=CONFIRMADA)
    d.partes_rut = None
    db.commit()
    drv = SinLitigantes(vacios=("C-1004-2026",))
    await _activa(db, drv)
    d = _dem(db, "C-1004-2026")
    assert (d.partes_rut, d.pdf_storage_key, d.pdf_intentos) == ([], "", 0)  # the state the code produces
    b = _busqueda(db, dias_atras=1)  # a newer search listed afterwards
    _fila(db, "C-1002-2026", b)
    later = AHORA + 2 * svc.PDF_AUTO_ESPERA  # the PDF backoff of C-1004 is over
    assert _activa_id(db, later) == b.id
    drv2 = Registro()
    await _activa(db, drv2, ahora=later)
    assert _modales(drv2) == ["modal:C-1002-2026"]  # S33.3: one modal per causa
    assert svc.busqueda_activa_con_presupuesto(db, HOY, later) is False
    assert svc.hay_pdf_automatico(db, later) is False


class _Reloj:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


class Adelanta(Registro):
    """Every modal takes 2 hours of fake clock, so a 1 h backoff expires in the middle of the run."""

    def __init__(self, reloj, **kw):
        super().__init__(**kw)
        self.reloj = reloj

    async def abrir_detalle(self, fila):
        self.reloj.t += timedelta(hours=2)
        return await super().abrir_detalle(fila)


@pytest.mark.asyncio
async def test_s32_1_a_search_dropped_mid_run_does_not_end_the_run(db):
    """Search A's failed candidate leaves its backoff mid-run: A is not worked again in this run (each
    candidate opened at most once), and the run goes on with search B instead of ending."""
    _catalogo(db)
    a = _busqueda(db, dias_atras=3)
    b = _busqueda(db, dias_atras=1)
    _fila(db, "C-1002-2026", a)  # fails at +2 h, backed off until +3 h
    _fila(db, "C-1003-2026", a)  # confirmed at +4 h: A is active again (C-1002 left its backoff)
    _fila(db, "C-1001-2026", b)
    _sin_pdf_automatico(db)  # only the confirmation phase, to keep the trace short
    reloj = _Reloj(AHORA)
    drv = Adelanta(reloj, fail_modal=("C-1002-2026",))
    r = await svc.trabajar_busqueda_activa(db, drv, hoy=HOY, reloj=reloj)
    assert _modales(drv) == ["modal:C-1002-2026", "modal:C-1003-2026", "modal:C-1001-2026"]
    assert r["busquedas"] == [a.id, b.id]


# --- PRESERVE: verifier regression probes ---------------------------------------------------------------
@pytest.mark.asyncio
async def test_preserve_a_candidate_is_opened_at_most_once_per_run_even_if_its_backoff_expires(db):
    _catalogo(db)
    a = _busqueda(db)
    _fila(db, "C-1002-2026", a)
    _fila(db, "C-1003-2026", a)
    reloj = _Reloj(AHORA)
    drv = Adelanta(reloj, fail_modal=("C-1002-2026",))
    await svc.trabajar_busqueda_activa(db, drv, hoy=HOY, reloj=reloj)
    assert _modales(drv).count("modal:C-1002-2026") == 1
    assert _dem(db, "C-1002-2026").confirmacion_intentos == 1


@pytest.mark.asyncio
async def test_preserve_the_hourly_ledger_counts_every_action_and_overshoots_by_at_most_one(db, monkeypatch):
    tope = 4
    monkeypatch.setattr(settings, "PUBLICO_MAX_ACCIONES_HORA", tope)
    _catalogo(db)
    a = _busqueda(db)
    _fila(db, "C-1002-2026", a)
    _fila(db, "C-1003-2026", a)
    _fila(db, "C-1004-2026", a)  # S33.3: a third causa so the one-pass run reaches the budget
    drv = Registro()
    r = await _activa(db, drv)
    assert r.get("tope_hora") is True
    assert drv.eventos == ["buscar:259:24-25", "modal:C-1002-2026", f"pdf:{DOC_2}",
                           "modal:C-1003-2026", f"pdf:{DOC_3}"]
    usadas = svc.acciones_usadas_hora(db, AHORA)
    assert usadas == len(drv.eventos) and usadas <= tope + 1  # the PDF after a paid modal never blocks
