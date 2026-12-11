"""S28: list first, confirm later.

S28.1 the listing saves every C row as a ``por_confirmar`` candidate (no modal) and the search is
``lista`` once every tribunal is listed. S28.2 one confirmation queue opens the modal (S29.1: never the
PDF): ``confirmada_sin_abogado`` / ``con_abogado`` / "no disponible" (never retried); legacy rows
lacking RUTs are the same queue. S28.3 priority tribunals/demandantes first, then newest.
"""

from datetime import date, datetime, timedelta

import pytest

from app.config import settings
from app.models.busqueda_publica import BusquedaPublica, BusquedaPublicaDemanda
from app.models.demanda_publica import CON_ABOGADO, CONFIRMADA, POR_CONFIRMAR, DemandaPublica
from app.models.revision_publica import CausaRevisada
from app.models.tribunal_publico import TribunalPublico
from app.scrapper.pjud.exceptions import PJUDBlockedError
from app.services import pjud_busqueda_fecha as svc
from tests.services.test_pjud_busqueda_fecha import (  # noqa: F401
    HOY,
    TRIB,
    D,
    FakeDriver,
    H,
    almacen,
    almacen_en_memoria,
    pedir_pdfs,
)

AHORA = datetime(2026, 11, 27, 12, 30)  # 09:30 Chile
D25 = date(2026, 11, 25)
C_ROLES = ["C-1001-2026", "C-1002-2026", "C-1003-2026", "C-1004-2026"]


@pytest.fixture(autouse=True)
def _cfg(monkeypatch):
    monkeypatch.setattr(svc, "extraer_texto_pdf", lambda data: "Demanda por la suma de $ 2.000.000" if data else "")
    monkeypatch.setattr(settings, "PUBLICO_FECHA_MAX_DETALLES", 0, raising=False)
    monkeypatch.setattr(settings, "PUBLICO_PAUSA_TRIBUNAL_S", 0)
    monkeypatch.setattr(settings, "PUBLICO_PAUSA_DETALLE_S", 0)
    monkeypatch.setattr(settings, "PUBLICO_MAX_ACCIONES_HORA", 0)


class Registro(FakeDriver):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.eventos: list[str] = []

    async def buscar(self, corte, tribunal, desde, hasta):
        self.eventos.append(f"buscar:{tribunal}:{desde.day}-{hasta.day}")
        return await super().buscar(corte, tribunal, desde, hasta)

    async def abrir_detalle(self, fila):
        self.eventos.append(f"modal:{fila.rol}")
        return await super().abrir_detalle(fila)

    async def descargar_demanda(self, valor):
        self.eventos.append(f"pdf:{valor}")
        return await super().descargar_demanda(valor)


def _catalogo(db, *pares):
    for v, n in pares or (("259", TRIB),):
        db.add(TribunalPublico(value=v, nombre=n, actualizado_at=datetime.utcnow()))
    db.commit()


def _busq(db, tribunales=("259",), desde=D, hasta=H, **kw):
    b = BusquedaPublica(desde=desde, hasta=hasta, tribunales=list(tribunales), estado="pendiente", **kw)
    db.add(b)
    db.commit()
    return b


async def _listar(db, drv, b, ahora=AHORA):
    return await svc.procesar_busqueda(db, drv, b, hoy=HOY, ahora=ahora)


async def _confirmar(db, drv, ahora=AHORA):
    return await svc.confirmar_pendientes(db, drv, hoy=HOY, ahora=ahora)


def _dem(db, rol, tribunal=TRIB):
    db.expire_all()
    return db.query(DemandaPublica).filter_by(rol=rol, tribunal=tribunal).one()


def _estados(db):
    db.expire_all()
    return {d.rol: d.estado_confirmacion for d in db.query(DemandaPublica)}


def _linked(db, b):
    return sorted(
        d.rol for d in db.query(DemandaPublica)
        .join(BusquedaPublicaDemanda, BusquedaPublicaDemanda.demanda_id == DemandaPublica.id)
        .filter(BusquedaPublicaDemanda.busqueda_id == b.id)
    )


# --- S28.1 listing ------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_listing_saves_every_c_row_as_por_confirmar_without_opening_a_modal(db):
    drv, b = Registro(), _busq(db)
    r = await _listar(db, drv, b)
    assert drv.eventos == ["buscar:259:24-26"] and drv.pdfs == []
    assert _estados(db) == {rol: POR_CONFIRMAR for rol in C_ROLES}  # E-/V- roles are never saved
    d = _dem(db, "C-1002-2026")
    assert (d.tribunal, d.fecha_ingreso, d.caratulado) == (TRIB, date(2026, 11, 25), "BANCO EJEMPLO S.A./FICTICIA TRES")
    assert (d.texto_demanda, d.partes_rut, d.pdf_storage_key, d.litigantes) == (None, None, None, [])
    assert _linked(db, b) == C_ROLES
    assert (b.estado, b.tribunales_total, b.tribunales_revisados) == ("lista", 1, 1)
    assert (b.encontradas, b.guardadas) == (4, 4) and b.terminada_at is not None
    assert r["tope"] is False
    assert svc.acciones_usadas_hora(db, AHORA) == 1  # only the search: no modal, no PDF
    assert db.query(CausaRevisada).count() == 0  # nothing is reviewed yet


@pytest.mark.asyncio
async def test_listing_counts_one_hourly_action_per_search_and_progress_per_tribunal(db, monkeypatch):
    monkeypatch.setattr(settings, "PUBLICO_MAX_ACCIONES_HORA", 1000)
    seen = []

    class Spy(Registro):
        async def buscar(self, corte, tribunal, desde, hasta):
            db.expire_all()
            seen.append(db.query(BusquedaPublica).one().tribunales_revisados)
            return await super().buscar(corte, tribunal, desde, hasta)

    b = _busq(db, tribunales=("259", "260"))
    await _listar(db, Spy(tribunales=[("259", TRIB), ("260", "2º")]), b)
    assert seen == [0, 1] and b.tribunales_revisados == 2 and b.estado == "lista"
    assert svc.acciones_usadas_hora(db, AHORA) == 2


@pytest.mark.asyncio
async def test_listing_skips_a_causa_known_with_lawyer_and_links_stored_ones(db):
    db.add(CausaRevisada(rol="C-1001-2026", tribunal=TRIB, tiene_abogado=True, revisada_at=datetime.utcnow()))
    viejo = DemandaPublica(rol="C-1002-2026", tribunal=TRIB, caratulado="x", fecha_ingreso=D25, litigantes=[{"participante": "DDO.", "persona": "", "nombre": "N"}])
    con = DemandaPublica(rol="C-1004-2026", tribunal=TRIB, caratulado="x", fecha_ingreso=D25, litigantes=[],
                         estado_confirmacion=CON_ABOGADO)
    db.add_all([viejo, con])
    db.commit()
    b = _busq(db)
    await _listar(db, Registro(), b)
    assert _estados(db) == {"C-1002-2026": CONFIRMADA, "C-1003-2026": POR_CONFIRMAR, "C-1004-2026": CON_ABOGADO}
    assert _linked(db, b) == ["C-1002-2026", "C-1003-2026"]
    assert (b.encontradas, b.guardadas) == (2, 1)


@pytest.mark.asyncio
async def test_listing_requeues_a_confirmed_causa_reviewed_more_than_7_days_ago(db):
    d = DemandaPublica(rol="C-1002-2026", tribunal=TRIB, caratulado="x", fecha_ingreso=D25,
                       litigantes=[{"participante": "DDO.", "persona": "", "nombre": "N"}],
                       partes_rut=[{"rol": "DDO.", "nombre": "N", "rut": "1-9"}], pdf_storage_key="k")
    db.add(d)
    db.commit()
    db.add(CausaRevisada(rol="C-1002-2026", tribunal=TRIB, tiene_abogado=False, demanda_id=d.id,
                         revisada_at=datetime.utcnow() - timedelta(days=8)))
    db.commit()
    await _listar(db, Registro(), _busq(db))
    assert _dem(db, "C-1002-2026").estado_confirmacion == POR_CONFIRMAR


@pytest.mark.asyncio
async def test_single_todos_search_lists_every_tribunal_in_one_action(db):
    from tests.services.test_pjud_busqueda_rapida import CATALOGO, Unica

    _catalogo(db, *CATALOGO)
    b = _busq(db, tribunales=("todos",))
    drv = Unica()
    r = await _listar(db, drv, b)
    assert drv.todos == [(D, H)] and drv.modales_abiertos == [] and drv.busquedas == []
    assert (b.estado, b.tribunales_revisados, b.encontradas) == ("lista", 3, 8)
    assert set(_estados(db).values()) == {POR_CONFIRMAR} and r["busqueda_unica"] is True


# --- S28.2 confirmation ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_confirmation_opens_each_candidate_without_reading_its_pdf(db):
    """S29.1 (was ``..._and_reads_the_pdf_at_once``, S28.2/S27.1): modal only, no PDF."""
    _catalogo(db)
    b = _busq(db)
    await _listar(db, Registro(), b)
    drv = Registro()
    r = await _confirmar(db, drv)
    assert _estados(db) == {"C-1001-2026": CON_ABOGADO, "C-1002-2026": CONFIRMADA,
                            "C-1003-2026": CONFIRMADA, "C-1004-2026": CON_ABOGADO}
    assert [e for e in drv.eventos if e.startswith("pdf:")] == []
    d2 = _dem(db, "C-1002-2026")
    assert d2.pdf_storage_key is None and almacen().objetos == {}
    assert (d2.texto_demanda, d2.monto) == (None, None) and d2.partes_rut and d2.litigantes
    assert d2.procedimiento == "Ejecutivo Obligación de Dar"
    d1 = _dem(db, "C-1001-2026")
    assert d1.pdf_storage_key == "" and d1.texto_demanda is None  # verifier B1: marked, never fetched
    db.expire_all()
    assert db.query(CausaRevisada).filter_by(rol="C-1001-2026").one().tiene_abogado is True
    assert db.query(CausaRevisada).filter_by(rol="C-1002-2026").one().demanda_id == d2.id
    b = db.get(BusquedaPublica, b.id)
    assert b.encontradas == 2  # con_abogado never counts as encontrada
    assert (r["confirmadas"], r["con_abogado"], r["no_disponibles"]) == (2, 2, 0)
    assert svc.hay_por_confirmar(db) is False
    drv2 = Registro()
    await _confirmar(db, drv2)
    assert drv2.eventos == []


@pytest.mark.asyncio
async def test_a_candidate_pjud_no_longer_returns_is_no_disponible_and_never_retried(db):
    _catalogo(db)
    db.add(DemandaPublica(rol="C-9999-2026", tribunal=TRIB, caratulado="x", fecha_ingreso=D25, litigantes=[],
                          estado_confirmacion=POR_CONFIRMAR))
    db.commit()
    drv = Registro()
    r = await _confirmar(db, drv)
    assert drv.eventos == ["buscar:259:25-25"] and r["no_disponibles"] == 1
    d = _dem(db, "C-9999-2026")
    assert d.estado_confirmacion == POR_CONFIRMAR and svc.no_disponible(d) is True
    assert svc.hay_por_confirmar(db) is False
    drv2 = Registro()
    await _confirmar(db, drv2)
    assert drv2.eventos == []


@pytest.mark.asyncio
async def test_a_requeued_causa_pjud_no_longer_returns_keeps_its_confirmation(db):
    _catalogo(db)
    db.add(DemandaPublica(rol="C-9999-2026", tribunal=TRIB, caratulado="x", fecha_ingreso=D25,
                          litigantes=[{"participante": "DDO.", "persona": "", "nombre": "N"}],
                          partes_rut=[{"rol": "DDO.", "nombre": "N", "rut": "1-9"}], pdf_storage_key="k",
                          estado_confirmacion=POR_CONFIRMAR))
    db.commit()
    await _confirmar(db, Registro())
    d = _dem(db, "C-9999-2026")
    assert (d.estado_confirmacion, d.pdf_storage_key) == (CONFIRMADA, "k")
    assert svc.hay_por_confirmar(db) is False


@pytest.mark.asyncio
async def test_unreadable_pdf_confirms_the_causa_and_is_retried_once_then_marked(db):
    """S29.3: now only for a requested PDF (the confirmation itself never reads it, S29.1)."""
    _catalogo(db)
    await _listar(db, Registro(), _busq(db, desde=D25, hasta=D25))
    pedir_pdfs(db)
    await _confirmar(db, Registro(pdf=None))
    d = _dem(db, "C-1002-2026")
    assert (d.estado_confirmacion, d.pdf_storage_key) == (CONFIRMADA, None)
    assert svc.hay_por_confirmar(db) is True  # one retry, through the same queue
    drv = Registro(pdf=None)
    await _confirmar(db, drv)
    assert [e for e in drv.eventos if e.startswith("modal:")] == ["modal:C-1002-2026", "modal:C-1003-2026"]
    assert _dem(db, "C-1002-2026").pdf_storage_key == svc.SIN_PDF
    assert svc.hay_por_confirmar(db) is False


@pytest.mark.asyncio
async def test_legacy_rows_lacking_rut_are_the_same_queue(db):
    """S29.1 (was ``..._lacking_rut_or_pdf_...``): completed by the modal only; the PDF waits for a request."""
    _catalogo(db)
    db.add(DemandaPublica(rol="C-1003-2026", tribunal=TRIB, caratulado="x", fecha_ingreso=D25, litigantes=[],
                          texto_demanda="viejo"))
    db.commit()
    assert svc.hay_por_confirmar(db) is True
    drv = Registro()
    r = await _confirmar(db, drv)
    d = _dem(db, "C-1003-2026")
    assert d.estado_confirmacion == CONFIRMADA and d.partes_rut and d.pdf_storage_key is None
    assert drv.pdfs == []
    assert r["completadas"] == 1 and svc.hay_por_confirmar(db) is False


@pytest.mark.asyncio
async def test_pjud_block_during_confirmation_propagates_and_keeps_the_candidate(db):
    """S29.3: the block now comes from a requested PDF read after its modal."""
    _catalogo(db)
    await _listar(db, Registro(), _busq(db, desde=D25, hasta=D25))
    pedir_pdfs(db)
    with pytest.raises(PJUDBlockedError):
        await _confirmar(db, Registro(pdf=PJUDBlockedError("La URL solicitada ha sido rechazada")))
    assert _dem(db, "C-1002-2026").estado_confirmacion == CONFIRMADA  # confirmed before its PDF
    assert _dem(db, "C-1003-2026").estado_confirmacion == POR_CONFIRMAR
    assert svc.hay_por_confirmar(db) is True


@pytest.mark.asyncio
async def test_confirmation_spends_the_hourly_budget_and_resumes_next_hour(db, monkeypatch):
    monkeypatch.setattr(settings, "PUBLICO_MAX_ACCIONES_HORA", 2)
    _catalogo(db)
    await _listar(db, Registro(), _busq(db, desde=D25, hasta=D25), ahora=datetime(2026, 11, 27, 11, 0))
    drv = Registro()
    r = await _confirmar(db, drv)
    assert r.get("tope_hora") is True
    assert drv.eventos == ["buscar:259:25-25", "modal:C-1002-2026"]  # S29.1: no PDF after the modal
    assert svc.confirmacion_con_presupuesto(db, HOY, AHORA) is False
    monkeypatch.setattr(settings, "PUBLICO_MAX_ACCIONES_HORA", 0)
    await _confirmar(db, Registro(), ahora=datetime(2026, 11, 27, 13, 0))
    assert set(_estados(db).values()) == {CONFIRMADA}


# --- S28.3 priority ----------------------------------------------------------------------------------
def _candidata(db, rol, fecha, tribunal=TRIB, caratulado="X / Y"):
    d = DemandaPublica(rol=rol, tribunal=tribunal, caratulado=caratulado, fecha_ingreso=fecha, litigantes=[],
                       estado_confirmacion=POR_CONFIRMAR)
    db.add(d)
    db.commit()
    return d


def _vincular(db, b, *ds):
    for d in ds:
        db.add(BusquedaPublicaDemanda(busqueda_id=b.id, demanda_id=d.id))
    db.commit()


def test_order_is_priority_tribunal_or_demandante_then_newest(db):
    _catalogo(db, ("259", TRIB), ("260", "2º Juzgado"))
    a = _candidata(db, "C-1-2026", date(2026, 11, 20))
    b_ = _candidata(db, "C-2-2026", date(2026, 11, 26))
    c = _candidata(db, "C-3-2026", date(2026, 11, 10), tribunal="2º Juzgado")
    d = _candidata(db, "C-4-2026", date(2026, 11, 5), caratulado="Banco Ejemplo S.A./PERSONA")
    e = _candidata(db, "C-5-2026", date(2026, 11, 22))  # not linked to the priority search
    busq = _busq(db, prioridad_tribunales=["260"], prioridad_demandantes=["banco ejemplo"])
    _vincular(db, busq, a, b_, c, d)
    assert [x.rol for x, _ in svc._pendientes_pjud(db)] == ["C-3-2026", "C-4-2026", "C-2-2026", "C-5-2026", "C-1-2026"]
    assert {x.rol: v for x, v in svc._pendientes_pjud(db)}["C-3-2026"] == "260"
    assert e.id


def test_without_priorities_the_newest_goes_first(db):
    _catalogo(db)
    _candidata(db, "C-1-2026", date(2026, 11, 20))
    _candidata(db, "C-2-2026", date(2026, 11, 26))
    legacy = DemandaPublica(rol="C-3-2026", tribunal=TRIB, caratulado="x", fecha_ingreso=date(2026, 11, 23), litigantes=[])
    db.add(legacy)
    db.commit()
    assert [x.rol for x, _ in svc._pendientes_pjud(db)] == ["C-2-2026", "C-3-2026", "C-1-2026"]


@pytest.mark.asyncio
async def test_one_search_per_tribunal_covers_the_older_candidates_of_the_next_month(db):
    _catalogo(db)
    _candidata(db, "C-1002-2026", date(2026, 11, 25))
    _candidata(db, "C-1004-2026", date(2026, 11, 24))
    drv = Registro()
    await _confirmar(db, drv)
    assert drv.eventos[0] == "buscar:259:24-25" and sum(e.startswith("buscar") for e in drv.eventos) == 1
