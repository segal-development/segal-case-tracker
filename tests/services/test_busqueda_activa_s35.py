"""S35 faster per-causa work inside the active search.

S35.1 the active search's queue is ordered S28.3 priority first, then tribunal, then the newest fecha de
ingreso, so a tribunal's causas are consecutive and reuse its fresh search answer (VIGENCIA_BUSQUEDA):
one search, then N modals + N PDFs. An answer that goes stale mid-group is searched again once.
S35.2 the pause before each modal is 10 s by default, with the same +/-25 % jitter.
PRESERVE: the hourly cap, the listing's share (S34), the S32.4 backoff and manual requests going first.
"""

from collections import Counter
from datetime import date, datetime, timedelta

import pytest

from app.config import settings
from app.models.busqueda_publica import BusquedaPublica, BusquedaPublicaDemanda
from app.models.demanda_publica import CONFIRMADA, POR_CONFIRMAR, DemandaPublica
from app.models.tribunal_publico import TribunalPublico
from app.scrapper.pjud import publico_fecha as pf
from app.services import pjud_busqueda_fecha as svc
from tests.services.test_busqueda_activa import _busqueda, _cfg, _dem  # noqa: F401
from tests.services.test_pjud_busqueda_fecha import FIX, HOY, TRIB, almacen_en_memoria  # noqa: F401
from tests.services.test_pjud_busqueda_pdf_pedido import AHORA, RUTS, Registro

TRIBS = {"259": TRIB, "260": "2º Juzgado Civil de Santiago", "261": "3º Juzgado Civil de Santiago"}
MODAL = (FIX / "modal_sin_abogado.html").read_text(encoding="utf-8")


class _Reloj:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


class Medio:
    """Deterministic jitter: the middle of the range (factor 1.0)."""

    def uniform(self, a, b):
        return (a + b) / 2


class PorTribunal(Registro):
    """A tribunal search answers only that tribunal's causas inside the range; every modal is a
    sin-abogado one with a "Texto Demanda" form. ``eventos`` keeps the order of every PJUD action."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.rows = []

    async def buscar(self, corte, tribunal, desde, hasta):
        self.eventos.append(f"buscar:{tribunal}")
        nombre = TRIBS.get(tribunal)
        return [r for r in self.rows if r.tribunal == nombre and desde <= r.fecha <= hasta]

    async def abrir_detalle(self, fila):
        self.eventos.append(f"modal:{fila.rol}")
        if fila.rol in self.fail_modal:
            raise RuntimeError("modal failed")
        return MODAL


def _catalogo(db):
    for v, n in TRIBS.items():
        db.add(TribunalPublico(value=v, nombre=n, actualizado_at=datetime.utcnow()))
    db.commit()


def _causa(db, drv, b, rol, valor, fecha, *, caratulado="A / B", estado=POR_CONFIRMAR, pedido=None):
    confirmada = estado == CONFIRMADA
    d = DemandaPublica(rol=rol, tribunal=TRIBS[valor], caratulado=caratulado, fecha_ingreso=fecha,
                       litigantes=[] if not confirmada else [{"participante": "DDO.", "nombre": "N"}],
                       partes_rut=RUTS if confirmada else None, estado_confirmacion=estado,
                       pdf_solicitado_at=pedido)
    db.add(d)
    db.flush()
    db.add(BusquedaPublicaDemanda(busqueda_id=b.id, demanda_id=d.id))
    db.commit()
    drv.rows.append(pf.FilaResultado(rol=rol, fecha=fecha, caratulado=caratulado, tribunal=TRIBS[valor],
                                     detalle="FAKE.JWT.LUPA"))
    return d


def _intercaladas(db, drv, b, por_tribunal):
    """``por_tribunal`` causas per tribunal, interleaved by date: the newest first alternates tribunals."""
    roles = {}
    n = 0
    for _ in range(por_tribunal):
        for valor in TRIBS:
            n += 1
            rol = f"C-{n}-2026"
            _causa(db, drv, b, rol, valor, date(2026, 11, 26) - timedelta(days=n))
            roles[rol] = valor
    return roles


def _correr(db, drv, reloj, **kw):
    async def sleep(s):
        reloj.t += timedelta(seconds=s)

    return svc.trabajar_busqueda_activa(db, drv, hoy=HOY, sleep=sleep, rng=Medio(), reloj=reloj, **kw)


def _por_tribunal(eventos, roles):
    """Counter of (action, tribunal): a PDF belongs to the modal right before it."""
    out: Counter = Counter()
    ultimo = None
    for e in eventos:
        que, _, quien = e.partition(":")
        if que == "buscar":
            out[(que, quien)] += 1
        elif que == "modal":
            ultimo = roles[quien]
            out[(que, ultimo)] += 1
        else:
            out[(que, ultimo)] += 1
    return out


def _modales(drv):
    return [e.split(":", 1)[1] for e in drv.eventos if e.startswith("modal:")]


def _busquedas_de(drv):
    return [e for e in drv.eventos if e.startswith("buscar:")]


# --- S35.1 queue order ---------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_s35_1_the_queue_groups_causas_by_tribunal_with_priorities_first(db):
    _catalogo(db)
    a = _busqueda(db)
    a.prioridad_demandantes = ["banco prio"]
    db.commit()
    drv = PorTribunal()
    _intercaladas(db, drv, a, 2)  # C-1/C-4 in 259, C-2/C-5 in 260, C-3/C-6 in 261, newest first by number
    _causa(db, drv, a, "C-7-2026", "261", date(2026, 11, 10), caratulado="BANCO PRIO / X")
    await _correr(db, drv, _Reloj(AHORA))
    assert _modales(drv) == ["C-7-2026",  # S28.3 priority first, even though it is the oldest
                             "C-1-2026", "C-4-2026",  # then tribunal 259, newest first
                             "C-2-2026", "C-5-2026",  # 260
                             "C-3-2026", "C-6-2026"]  # 261
    assert _busquedas_de(drv) == ["buscar:261", "buscar:259", "buscar:260", "buscar:261"]


@pytest.mark.asyncio
async def test_s35_1_each_tribunal_costs_one_search_then_its_modals_and_pdfs(db, monkeypatch):
    """5 causas per tribunal, interleaved by date with 2 other tribunals. Each pass waits 2 min of fake
    clock, so in date order a tribunal's 5th causa came 24 min after its search (stale: searched again);
    grouped, a tribunal's 5 causas fit in its answer's 20 min."""
    monkeypatch.setattr(settings, "PUBLICO_PAUSA_DETALLE_S", 120)
    _catalogo(db)
    a = _busqueda(db)
    drv = PorTribunal()
    roles = _intercaladas(db, drv, a, 5)
    r = await _correr(db, drv, _Reloj(AHORA))
    cuenta = _por_tribunal(drv.eventos, roles)
    for valor in TRIBS:
        assert (cuenta[("buscar", valor)], cuenta[("modal", valor)], cuenta[("pdf", valor)]) == (1, 5, 5), cuenta
    assert len(drv.eventos) == 33 and r["pdfs"] == 15


@pytest.mark.asyncio
async def test_s35_1_an_answer_that_goes_stale_mid_group_is_searched_again_once(db, monkeypatch):
    """15 causas of one tribunal, 2 min each: the answer is stale at the 12th causa (22 min), the new
    answer serves the rest of the group."""
    monkeypatch.setattr(settings, "PUBLICO_PAUSA_DETALLE_S", 120)
    _catalogo(db)
    a = _busqueda(db)
    drv = PorTribunal()
    for n in range(1, 16):
        _causa(db, drv, a, f"C-{n}-2026", "259", date(2026, 11, 26) - timedelta(days=n))
    await _correr(db, drv, _Reloj(AHORA))
    assert _busquedas_de(drv) == ["buscar:259", "buscar:259"]
    assert drv.eventos.index("buscar:259", 1) == 1 + 2 * 11  # right before the 12th modal
    assert len(_modales(drv)) == 15 and sum(e.startswith("pdf:") for e in drv.eventos) == 15


# --- S35.2 the pause before each modal -----------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("extremo,esperado", [(0.75, 7.5), (1.25, 12.5)])
async def test_s35_2_the_default_pause_before_a_modal_is_10_s_with_25_percent_jitter(db, monkeypatch,
                                                                                     extremo, esperado):
    defecto = type(settings).model_fields["PUBLICO_PAUSA_DETALLE_S"].default
    assert defecto == 10
    monkeypatch.setattr(settings, "PUBLICO_PAUSA_DETALLE_S", defecto)
    _catalogo(db)
    a = _busqueda(db)
    drv = PorTribunal()
    _causa(db, drv, a, "C-1-2026", "259", date(2026, 11, 25))
    pausas: list[float] = []

    class Extremo:
        def uniform(self, lo, hi):
            assert (lo, hi) == (0.75, 1.25)
            return extremo

    async def sleep(s):
        pausas.append(s)

    await svc.trabajar_busqueda_activa(db, drv, hoy=HOY, ahora=AHORA, sleep=sleep, rng=Extremo())
    assert pausas == [esperado]


# --- PRESERVE ------------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_s35_preserve_the_hourly_cap_stops_before_a_modal_and_the_next_hour_goes_on(db, monkeypatch):
    monkeypatch.setattr(settings, "PUBLICO_MAX_ACCIONES_HORA", 5)
    _catalogo(db)
    a = _busqueda(db)
    drv = PorTribunal()
    _intercaladas(db, drv, a, 3)  # 259: C-1, C-4, C-7
    r = await _correr(db, drv, _Reloj(AHORA))
    assert r.get("tope_hora") is True
    assert [e.split(":")[0] for e in drv.eventos] == ["buscar", "modal", "pdf", "modal", "pdf"]
    assert _modales(drv) == ["C-1-2026", "C-4-2026"]
    assert svc.acciones_usadas_hora(db, AHORA) == 5
    drv.eventos.clear()
    siguiente = AHORA + timedelta(hours=1)
    await _correr(db, drv, _Reloj(siguiente))
    assert drv.eventos[:4] == ["buscar:259", "modal:C-7-2026", "pdf:FAKE.JWT.DEMANDA-2", "buscar:260"]
    usadas = svc.acciones_usadas_hora(db, siguiente)
    assert usadas == len(drv.eventos) == 6  # the PDF after a paid modal never blocks: 1 over the cap at most


@pytest.mark.asyncio
async def test_s35_preserve_the_listing_share_and_the_grouped_active_search_share_the_hour(db, monkeypatch):
    """S34.1: the listing's pauses are spent on the active search (grouped by tribunal) and the listing
    stops at its own share without stopping the active search."""
    monkeypatch.setattr(settings, "PUBLICO_PAUSA_TRIBUNAL_S", 60)
    monkeypatch.setattr(settings, "PUBLICO_PAUSA_DETALLE_S", 10)
    monkeypatch.setattr(settings, "PUBLICO_LISTADO_MAX_ACCIONES_HORA", 2)
    _catalogo(db)
    a = _busqueda(db)
    drv = PorTribunal()
    _intercaladas(db, drv, a, 3)
    listado = BusquedaPublica(desde=date(2026, 11, 24), hasta=date(2026, 11, 26), tribunales=["300", "301", "302"],
                              estado="pendiente", creada_at=AHORA)
    db.add(listado)
    db.commit()
    reloj = _Reloj(AHORA)

    async def sleep(s):
        reloj.t += timedelta(seconds=s)

    trabajo = svc.TrabajoActivo(db, drv, hoy=HOY, sleep=sleep, rng=Medio(), reloj=reloj)
    resumen = await svc.procesar_busqueda(db, drv, listado, hoy=HOY, sleep=sleep, rng=Medio(), reloj=reloj,
                                          entre_tribunales=trabajo.entre_tribunales)
    await svc.trabajar_busqueda_activa(db, drv, trabajo=trabajo)
    assert resumen.get("tope_listado") is True and "tope_hora" not in resumen
    assert db.get(BusquedaPublica, listado.id).estado == "en_curso"
    assert svc.acciones_listado_hora(db, AHORA) == 2
    assert [e for e in _busquedas_de(drv) if e[-3:] in TRIBS] == ["buscar:259", "buscar:260", "buscar:261"]
    assert _modales(drv) == ["C-1-2026", "C-4-2026", "C-7-2026", "C-2-2026", "C-5-2026", "C-8-2026",
                             "C-3-2026", "C-6-2026", "C-9-2026"]
    assert drv.eventos.index("buscar:301") > drv.eventos.index("modal:C-1-2026")  # the pause did work
    assert svc.acciones_usadas_hora(db, AHORA) == 2 + 3 + 9 + 9


@pytest.mark.asyncio
async def test_s35_preserve_a_failing_causa_backs_off_and_the_next_of_its_tribunal_proceeds(db):
    _catalogo(db)
    a = _busqueda(db)
    drv = PorTribunal(fail_modal=("C-1-2026",))
    _intercaladas(db, drv, a, 2)
    r = await _correr(db, drv, _Reloj(AHORA))
    assert _modales(drv) == ["C-1-2026", "C-4-2026", "C-2-2026", "C-5-2026", "C-3-2026", "C-6-2026"]
    assert _busquedas_de(drv) == ["buscar:259", "buscar:260", "buscar:261"]
    d1 = _dem(db, "C-1-2026")
    assert d1.estado_confirmacion == POR_CONFIRMAR
    assert (d1.confirmacion_intentos, d1.confirmacion_reintento_at) == (1, AHORA + svc.PDF_AUTO_ESPERA)
    assert r["fallos"] == 1 and r["pdfs"] == 5


@pytest.mark.asyncio
async def test_s35_preserve_a_manual_request_of_another_search_goes_first(db):
    _catalogo(db)
    a = _busqueda(db, dias_atras=3)
    b = _busqueda(db, dias_atras=1)
    drv = PorTribunal()
    _intercaladas(db, drv, a, 2)
    _causa(db, drv, b, "C-9-2026", "261", date(2026, 11, 1), estado=CONFIRMADA, pedido=datetime(2026, 11, 27, 10))
    await _correr(db, drv, _Reloj(AHORA))
    assert drv.eventos[:3] == ["buscar:261", "modal:C-9-2026", "pdf:FAKE.JWT.DEMANDA-2"]
    assert _modales(drv)[1:] == ["C-1-2026", "C-4-2026", "C-2-2026", "C-5-2026", "C-3-2026", "C-6-2026"]
    d9 = _dem(db, "C-9-2026")
    assert d9.pdf_storage_key is not None and d9.pdf_solicitado_at is None
