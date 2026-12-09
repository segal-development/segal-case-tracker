"""S14: reuse what was already consulted (tribunal+day cache and per-causa revisions)."""

from datetime import date, datetime, timedelta

import pytest

from app.config import settings
from app.models.busqueda_fecha_run import BusquedaFechaRun
from app.models.busqueda_publica import BusquedaPublica, BusquedaPublicaDemanda
from app.models.demanda_publica import DemandaPublica
from app.models.revision_publica import CausaRevisada, TribunalDiaRevisado
from app.models.tribunal_publico import TribunalPublico
from app.services import pjud_busqueda_fecha as svc
from tests.services.test_pjud_busqueda_fecha import FIX, TRIB, FakeDriver, almacen_en_memoria  # noqa: F401 — S27.1 PDFs go to memory

D24, D25, D26 = date(2026, 11, 24), date(2026, 11, 25), date(2026, 11, 26)
HOY_VIEJO = date(2026, 12, 10)  # 24..26 Nov are all more than 3 days old
HOY_RECIENTE = date(2026, 11, 27)  # 24..26 Nov are all within 3 days


@pytest.fixture(autouse=True)
def _cfg(db, monkeypatch):
    monkeypatch.setattr(svc, "extraer_texto_pdf", lambda data: "TEXTO" if data else "")
    monkeypatch.setattr(settings, "PUBLICO_FECHA_MAX_DETALLES", 150, raising=False)
    monkeypatch.setattr(settings, "PUBLICO_PAUSA_TRIBUNAL_S", 0)  # never really sleep (S22)
    monkeypatch.setattr(settings, "PUBLICO_PAUSA_DETALLE_S", 0)
    monkeypatch.setattr(settings, "PUBLICO_MAX_ACCIONES_HORA", 0)
    db.add(TribunalPublico(value="259", nombre=TRIB, actualizado_at=datetime.utcnow()))
    db.commit()


def _busq(db, desde=D24, hasta=D26):
    b = BusquedaPublica(desde=desde, hasta=hasta, tribunales=["259"], estado="pendiente")
    db.add(b)
    db.commit()
    return b


def _dem(db, rol, fecha, tribunal=TRIB):
    d = DemandaPublica(rol=rol, tribunal=tribunal, caratulado="A / B", fecha_ingreso=fecha, litigantes=[])
    db.add(d)
    db.commit()
    return d


def _dias(db, *dias, trib="259"):
    for d in dias:
        db.add(TribunalDiaRevisado(tribunal_value=trib, fecha=d, revisado_at=datetime.utcnow()))
    db.commit()


def _rev(db, rol, *, abogado, hace_dias=0, demanda=None, tribunal=TRIB):
    db.add(CausaRevisada(
        rol=rol, tribunal=tribunal, tiene_abogado=abogado,
        revisada_at=datetime.utcnow() - timedelta(days=hace_dias, minutes=5),
        demanda_id=demanda.id if demanda else None,
    ))
    db.commit()


def _linked(db, b):
    return sorted(
        d.rol for d in db.query(DemandaPublica)
        .join(BusquedaPublicaDemanda, BusquedaPublicaDemanda.demanda_id == DemandaPublica.id)
        .filter(BusquedaPublicaDemanda.busqueda_id == b.id, DemandaPublica.estado_confirmacion != "con_abogado")
    )


def _get_rev(db, rol):
    db.expire_all()
    return db.query(CausaRevisada).filter_by(rol=rol, tribunal=TRIB).one_or_none()


async def _proc(db, drv, b, hoy=HOY_VIEJO):
    """S28.1 listing phase."""
    return await svc.procesar_busqueda(db, drv, b, hoy=hoy)


async def _proc_y_confirmar(db, drv, b, hoy=HOY_VIEJO):
    """Listing, then the S28.2 confirmation queue (one station run)."""
    r = await svc.procesar_busqueda(db, drv, b, hoy=hoy)
    c = await svc.confirmar_pendientes(db, drv, hoy=hoy)
    db.refresh(b)
    return {**r, "tope": bool(c.get("tope"))}


# --- tribunal + day cache ------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_cache_hit_queries_nothing_and_links_the_stored_causas(db):
    a, c = _dem(db, "C-1002-2026", D25), _dem(db, "C-1003-2026", D25)
    _dem(db, "C-9-2026", D25, tribunal="otro tribunal")  # another tribunal: not linked
    _dem(db, "C-8-2026", date(2026, 11, 20))  # outside the range: not linked
    con_abogado = _dem(db, "C-7-2026", D24)
    _rev(db, "C-7-2026", abogado=True, demanda=con_abogado)  # later found with a lawyer: not linked
    _dias(db, D24, D25, D26)
    drv, b = FakeDriver(), _busq(db)
    await _proc(db, drv, b)
    assert drv.busquedas == [] and drv.modales_abiertos == []
    assert _linked(db, b) == ["C-1002-2026", "C-1003-2026"] and {a.id, c.id}
    assert (b.estado, b.encontradas, b.guardadas, b.tribunales_revisados) == ("lista", 2, 0, 1)


@pytest.mark.asyncio
async def test_recent_days_are_always_queried_again(db):
    _dias(db, D24, D25, D26)
    drv = FakeDriver()
    await _proc(db, drv, _busq(db), hoy=HOY_RECIENTE)
    assert drv.busquedas == [("0", "259", D24, D26)]


@pytest.mark.asyncio
async def test_day_exactly_three_days_old_is_still_recent(db):
    _dias(db, D24)
    drv = FakeDriver()
    await _proc(db, drv, _busq(db, D24, D24), hoy=D24 + timedelta(days=3))
    assert drv.busquedas == [("0", "259", D24, D24)]
    drv2 = FakeDriver()
    await _proc(db, drv2, _busq(db, D24, D24), hoy=D24 + timedelta(days=4))
    assert drv2.busquedas == []


@pytest.mark.asyncio
async def test_mixed_range_queries_one_run_of_missing_days(db):
    _dem(db, "C-1002-2026", D25)
    _dias(db, D24, D25)
    drv, b = FakeDriver(), _busq(db)
    await _proc(db, drv, b)
    assert drv.busquedas == [("0", "259", D26, D26)]
    assert "C-1002-2026" in _linked(db, b)  # day 25 came from the cache


@pytest.mark.asyncio
async def test_one_search_per_contiguous_run_of_missing_days(db):
    _dias(db, D25)
    drv = FakeDriver()
    await _proc(db, drv, _busq(db))
    assert drv.busquedas == [("0", "259", D24, D24), ("0", "259", D26, D26)]


@pytest.mark.asyncio
async def test_unknown_tribunal_name_never_uses_the_cache(db):
    db.query(TribunalPublico).delete()
    db.commit()
    _dias(db, D24, D25, D26)
    drv = FakeDriver()
    await _proc(db, drv, _busq(db))
    assert drv.busquedas == [("0", "259", D24, D26)]


# --- per-causa revisions -----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_causa_reviewed_with_lawyer_is_never_reopened(db):
    _rev(db, "C-1001-2026", abogado=True, hace_dias=30)
    drv, b = FakeDriver(), _busq(db)
    await _proc(db, drv, b, hoy=HOY_RECIENTE)
    assert "C-1001-2026" not in drv.modales_abiertos
    assert "C-1001-2026" not in _linked(db, b)
    assert db.query(DemandaPublica).filter_by(rol="C-1001-2026").count() == 0


@pytest.mark.asyncio
async def test_every_opened_causa_is_recorded(db):
    b = _busq(db)
    await _proc_y_confirmar(db, FakeDriver(), b, hoy=HOY_RECIENTE)
    ok = db.query(DemandaPublica).filter_by(rol="C-1002-2026").one()
    r = _get_rev(db, "C-1002-2026")
    assert (r.tiene_abogado, r.demanda_id) == (False, ok.id)
    assert abs(r.revisada_at - datetime.utcnow()) < timedelta(minutes=1)
    assert _get_rev(db, "C-1001-2026").tiene_abogado is True
    con = db.query(DemandaPublica).filter_by(rol="C-1001-2026").one()  # S28.2: kept as con_abogado
    assert (con.estado_confirmacion, _get_rev(db, "C-1001-2026").demanda_id) == ("con_abogado", con.id)
    assert _get_rev(db, "C-1004-2026").tiene_abogado is True
    assert _get_rev(db, "E-967-2026") is None  # not a C role: never reviewed


@pytest.mark.asyncio
async def test_no_per_search_memo_is_kept_in_the_runs(db):
    await _proc(db, FakeDriver(), _busq(db), hoy=HOY_RECIENTE)
    assert [r.corte for r in db.query(BusquedaFechaRun)] == ["0"]


@pytest.mark.asyncio
async def test_without_lawyer_reviewed_within_7_days_is_linked_not_reopened(db):
    d = _dem(db, "C-1002-2026", D25)
    _rev(db, "C-1002-2026", abogado=False, hace_dias=6, demanda=d)
    drv, b = FakeDriver(), _busq(db)
    await _proc(db, drv, b, hoy=HOY_RECIENTE)
    assert "C-1002-2026" not in drv.modales_abiertos and drv.pdfs.count("x") == 0
    assert "C-1002-2026" in _linked(db, b)


@pytest.mark.asyncio
async def test_stored_causa_without_revision_is_linked_without_modal_and_recorded(db):
    d = _dem(db, "C-1002-2026", D25)
    drv, b = FakeDriver(), _busq(db)
    await _proc(db, drv, b, hoy=HOY_RECIENTE)
    assert "C-1002-2026" not in drv.modales_abiertos and "C-1002-2026" in _linked(db, b)
    assert _get_rev(db, "C-1002-2026").demanda_id == d.id


@pytest.mark.asyncio
async def test_older_than_7_days_is_reopened_and_still_without_lawyer_is_linked(db):
    d = _dem(db, "C-1002-2026", D25)
    _rev(db, "C-1002-2026", abogado=False, hace_dias=8, demanda=d)
    drv, b = FakeDriver(), _busq(db)
    await _proc_y_confirmar(db, drv, b, hoy=HOY_RECIENTE)
    assert "C-1002-2026" in drv.modales_abiertos and "C-1002-2026" in _linked(db, b)
    assert b.guardadas == 3  # C-1001, C-1003, C-1004 are new candidates; C-1002 was already stored
    assert db.query(DemandaPublica).filter_by(rol="C-1002-2026").one().estado_confirmacion == "confirmada_sin_abogado"
    assert abs(_get_rev(db, "C-1002-2026").revisada_at - datetime.utcnow()) < timedelta(minutes=1)


@pytest.mark.asyncio
async def test_older_than_7_days_and_lawyer_found_is_unlinked(db):
    d = _dem(db, "C-1002-2026", D25)
    _rev(db, "C-1002-2026", abogado=False, hace_dias=8, demanda=d)

    class ConAbogado(FakeDriver):
        async def abrir_detalle(self, fila):
            self.modales_abiertos.append(fila.rol)
            return (FIX / "modal_con_abogado.html").read_text(encoding="utf-8")

    drv, b = ConAbogado(), _busq(db)
    await _proc_y_confirmar(db, drv, b, hoy=HOY_RECIENTE)
    assert "C-1002-2026" in drv.modales_abiertos
    assert "C-1002-2026" not in _linked(db, b)
    assert _get_rev(db, "C-1002-2026").tiene_abogado is True


@pytest.mark.asyncio
async def test_reopening_spends_the_daily_cap(db, monkeypatch):
    monkeypatch.setattr(settings, "PUBLICO_FECHA_MAX_DETALLES", 1, raising=False)
    d = _dem(db, "C-1002-2026", D25)
    _rev(db, "C-1002-2026", abogado=False, hace_dias=8, demanda=d)
    drv, b = FakeDriver(), _busq(db)
    r = await _proc_y_confirmar(db, drv, b, hoy=HOY_RECIENTE)
    assert r["tope"] is True and svc.detalles_usados_hoy(db, HOY_RECIENTE) == 1


# --- a day is closed only when complete --------------------------------------------------------
@pytest.mark.asyncio
async def test_complete_tribunal_marks_every_queried_day_including_empty_ones(db):
    b = _busq(db, date(2026, 11, 22), D26)
    await _proc(db, FakeDriver(), b)
    db.expire_all()
    rows = db.query(TribunalDiaRevisado).all()
    assert sorted(r.fecha for r in rows) == [date(2026, 11, 22) + timedelta(days=i) for i in range(5)]
    assert {r.tribunal_value for r in rows} == {"259"}
    assert all(abs(r.revisado_at - datetime.utcnow()) < timedelta(minutes=1) for r in rows)


@pytest.mark.asyncio
async def test_requerying_a_recent_day_updates_instead_of_duplicating(db):
    await _proc(db, FakeDriver(), _busq(db), hoy=HOY_RECIENTE)
    await _proc(db, FakeDriver(), _busq(db), hoy=HOY_RECIENTE)
    assert db.query(TribunalDiaRevisado).count() == 3


@pytest.mark.asyncio
async def test_listed_days_are_closed_even_when_the_daily_cap_stops_the_confirmation(db, monkeypatch):
    """Was ``test_cap_hit_marks_no_day``: S28.1 a day is complete once every C row is saved as a
    candidate; the daily modal cap only delays their confirmation."""
    monkeypatch.setattr(settings, "PUBLICO_FECHA_MAX_DETALLES", 1, raising=False)
    r = await _proc_y_confirmar(db, FakeDriver(), _busq(db), hoy=HOY_RECIENTE)
    assert r["tope"] is True and db.query(TribunalDiaRevisado).count() == 3


@pytest.mark.asyncio
async def test_search_error_marks_no_day_but_other_tribunals_still_do(db):
    db.add(TribunalPublico(value="260", nombre="2º", actualizado_at=datetime.utcnow()))
    db.commit()

    class Mala(FakeDriver):
        async def buscar(self, corte, tribunal, desde, hasta):
            if tribunal == "259":
                raise RuntimeError("x")
            return await super().buscar(corte, tribunal, desde, hasta)

    b = BusquedaPublica(desde=D24, hasta=D26, tribunales=["259", "260"], estado="pendiente")
    db.add(b)
    db.commit()
    await _proc(db, Mala(tribunales=[("259", TRIB), ("260", "2º")]), b)
    assert {r.tribunal_value for r in db.query(TribunalDiaRevisado)} == {"260"}


@pytest.mark.asyncio
async def test_failed_run_in_a_mixed_range_marks_nothing_new(db):
    _dias(db, D25)
    drv = FakeDriver(fail_search=True)
    await _proc(db, drv, _busq(db))
    assert [r.fecha for r in db.query(TribunalDiaRevisado)] == [D25]
