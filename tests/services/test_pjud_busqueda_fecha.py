"""On-request public date search → DemandaPublica rows linked to the search.

S28: ``procesar_busqueda`` lists (candidates ``por_confirmar``) and ``confirmar_pendientes`` opens the
modals; ``_proc`` runs both, as one station run does.
"""

from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from app.config import settings
from app.models.busqueda_publica import BusquedaPublica, BusquedaPublicaDemanda
from app.models.court import Court
from app.models.demanda_publica import CON_ABOGADO, DemandaPublica
from app.models.tribunal_publico import TribunalPublico
from app.scrapper.pjud import publico_fecha as pf
from app.services import pjud_busqueda_fecha as svc
from app.services import storage_service

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "pjud_publico"
TRIB = "1º Juzgado Civil de Santiago"

# row → modal fixture
MODALES = {
    "C-1001-2026": "modal_con_abogado.html",
    "C-1002-2026": "modal_sin_abogado.html",
    "C-1003-2026": "modal_dos_demandados_sin_abogado.html",
    "C-1004-2026": "modal_con_apoderado_ddo.html",
}


class FakeDriver:
    def __init__(self, *, pdf: "bytes | Exception" = b"%PDF", fail_modal=(), fail_search=False, tribunales=None):
        self.rows = pf.parse_resultados((FIX / "resultados_fecha.html").read_text(encoding="utf-8"))
        self.pdf = pdf
        self.fail_modal = set(fail_modal)
        self.fail_search = fail_search
        self.tribunales = tribunales if tribunales is not None else [("259", TRIB)]
        self.modales_abiertos: list[str] = []
        self.busquedas: list[tuple] = []
        self.listados: list[str] = []
        self.pdfs: list[str] = []

    async def listar_tribunales(self, corte):
        self.listados.append(corte)
        return list(self.tribunales)

    async def buscar(self, corte, tribunal, desde, hasta):
        self.busquedas.append((corte, tribunal, desde, hasta))
        if self.fail_search:
            raise RuntimeError("search failed")
        return [r for r in self.rows if desde <= r.fecha <= hasta]

    async def abrir_detalle(self, fila):
        self.modales_abiertos.append(fila.rol)
        if fila.rol in self.fail_modal:
            raise RuntimeError("modal failed")
        return (FIX / MODALES[fila.rol]).read_text(encoding="utf-8")

    async def descargar_demanda(self, valor) -> "bytes | None":
        self.pdfs.append(valor)
        if isinstance(self.pdf, Exception):
            raise self.pdf
        return self.pdf


class FakeAlmacen:
    """In-memory storage backend: the tests never write to disk nor to a bucket (S27.1)."""

    def __init__(self, fallo: "Exception | None" = None):
        self.objetos: dict[str, bytes] = {}
        self.tipos: dict[str, str] = {}
        self.fallo = fallo

    def upload(self, data: bytes, key: str, content_type: str = "application/pdf") -> str:
        if self.fallo is not None:
            raise self.fallo
        self.objetos[key] = data
        self.tipos[key] = content_type
        return f"mem://{key}"

    def retrieve(self, key: str) -> bytes:
        return self.objetos[key]


@pytest.fixture(autouse=True)
def almacen_en_memoria(monkeypatch):
    """Every module that runs the station imports this fixture: PDFs go to memory, never to disk."""
    fake = FakeAlmacen()
    monkeypatch.setattr(storage_service, "get_storage_backend", lambda *a, **k: fake)
    return fake


def almacen() -> FakeAlmacen:
    """The in-memory backend installed by ``almacen_en_memoria`` for the current test."""
    fake = storage_service.get_storage_backend()
    assert isinstance(fake, FakeAlmacen)
    return fake


@pytest.fixture(autouse=True)
def _text(monkeypatch):
    monkeypatch.setattr(svc, "extraer_texto_pdf", lambda data: "TEXTO DE LA DEMANDA" if data else "")
    monkeypatch.setattr(settings, "PUBLICO_FECHA_MAX_DETALLES", 150, raising=False)
    monkeypatch.setattr(settings, "PUBLICO_PAUSA_TRIBUNAL_S", 0)  # never really sleep (S22)
    monkeypatch.setattr(settings, "PUBLICO_PAUSA_DETALLE_S", 0)
    monkeypatch.setattr(settings, "PUBLICO_MAX_ACCIONES_HORA", 0)


D = date(2026, 11, 24)
H = date(2026, 11, 26)
HOY = date(2026, 11, 27)


def _busq(db, tribunales=("259",), desde=D, hasta=H, **kw):
    b = BusquedaPublica(desde=desde, hasta=hasta, tribunales=list(tribunales), estado="pendiente", **kw)
    db.add(b)
    db.commit()
    return b


def _catalogo_de(db, driver):
    """The confirmation maps the causa's tribunal name to its PJUD value through the catalogue."""
    existentes = {v for (v,) in db.query(TribunalPublico.value)}
    for v, n in driver.tribunales:
        if v not in existentes:
            db.add(TribunalPublico(value=v, nombre=n, actualizado_at=datetime.utcnow()))
    db.commit()


async def _listar(db, driver, b, hoy=HOY):
    """S28.1 listing phase only."""
    return await svc.procesar_busqueda(db, driver, b, hoy=hoy)


async def _proc(db, driver, b, hoy=HOY):
    """S28: the listing, then the confirmation queue, as one station run does."""
    r = await svc.procesar_busqueda(db, driver, b, hoy=hoy)
    _catalogo_de(db, driver)
    c = await svc.confirmar_pendientes(db, driver, hoy=hoy)
    db.refresh(b)
    return {**r, "tope": bool(c.get("tope")), "confirmacion": c}


PEDIDO_AT = datetime(2026, 11, 27, 10, 0)


def pedir_pdfs(db, at=PEDIDO_AT):
    """S29.2: request the PDF of every visible row without one, as the page's "Traer PDF" does."""
    for d in db.query(DemandaPublica).filter(DemandaPublica.pdf_storage_key.is_(None),
                                             DemandaPublica.estado_confirmacion != CON_ABOGADO):
        d.pdf_solicitado_at = at
    db.commit()


async def _proc_con_pdf(db, driver, b, hoy=HOY, ahora=None):
    """S29.3: the listing, every candidate's PDF requested, then the queue (modal + PDF right after it)."""
    r = await svc.procesar_busqueda(db, driver, b, hoy=hoy, ahora=ahora)
    _catalogo_de(db, driver)
    pedir_pdfs(db)
    c = await svc.confirmar_pendientes(db, driver, hoy=hoy, ahora=ahora)
    db.refresh(b)
    return {**r, "tope": bool(c.get("tope")), "confirmacion": c}


def _roles(db):
    """Causas shown on the page: every state but ``con_abogado``."""
    return sorted(r.rol for r in db.query(DemandaPublica).filter(DemandaPublica.estado_confirmacion != CON_ABOGADO))


def _linked(db, b):
    return sorted(
        d.rol for d in db.query(DemandaPublica)
        .join(BusquedaPublicaDemanda, BusquedaPublicaDemanda.demanda_id == DemandaPublica.id)
        .filter(BusquedaPublicaDemanda.busqueda_id == b.id, DemandaPublica.estado_confirmacion != CON_ABOGADO)
    )


@pytest.mark.asyncio
async def test_stores_only_causas_without_defendant_lawyer_and_links_them(db):
    drv, b = FakeDriver(), None
    b = _busq(db)
    await _proc(db, drv, b)
    assert _roles(db) == ["C-1002-2026", "C-1003-2026"]
    assert _linked(db, b) == _roles(db)
    assert "E-967-2026" not in drv.modales_abiertos and "V-77-2026" not in drv.modales_abiertos
    assert (b.estado, b.encontradas, b.guardadas) == ("lista", 2, 4)  # S28.1: every C row saved as a candidate
    assert (b.tribunales_total, b.tribunales_revisados) == (1, 1)
    assert b.iniciada_at is not None and b.terminada_at is not None


@pytest.mark.asyncio
async def test_one_search_call_per_tribunal_with_corte_zero_and_whole_range(db):
    drv = FakeDriver(tribunales=[("259", TRIB), ("260", "2º")])
    await _listar(db, drv, _busq(db, tribunales=("259", "260")))
    assert drv.busquedas == [("0", "259", D, H), ("0", "260", D, H)]
    assert drv.listados == []  # a search never lists tribunals


@pytest.mark.asyncio
async def test_todos_expands_to_the_catalogue(db):
    for v in ("259", "260", "261"):
        db.add(TribunalPublico(value=v, nombre=f"T{v}", actualizado_at=datetime.utcnow()))
    db.commit()
    drv = FakeDriver()
    b = _busq(db, tribunales=("todos",))
    await _proc(db, drv, b)
    assert [x[1] for x in drv.busquedas] == ["259", "260", "261"]
    assert b.tribunales == ["todos"] and b.tribunales_total == 3 and b.tribunales_revisados == 3


@pytest.mark.asyncio
async def test_todos_with_empty_catalogue_is_fallida(db):
    b = _busq(db, tribunales=("todos",))
    await _proc(db, FakeDriver(), b)
    assert b.estado == "fallida" and b.ultimo_error


@pytest.mark.asyncio
async def test_stored_fields_pdf_text_and_no_rut(db):
    await _proc_con_pdf(db, FakeDriver(), _busq(db))  # S29.3: the text comes from a requested PDF
    d = db.query(DemandaPublica).filter_by(rol="C-1002-2026").one()
    assert d.tribunal == TRIB
    assert d.caratulado == "BANCO EJEMPLO S.A./FICTICIA TRES"
    assert d.fecha_ingreso == date(2026, 11, 25)
    assert d.texto_demanda == "TEXTO DE LA DEMANDA"
    assert {x["participante"] for x in d.litigantes} == {"DTE.", "AB.DTE", "AP.DTE", "DDO."}
    for x in d.litigantes:
        assert set(x) == {"participante", "persona", "nombre"}
    assert "66666666" not in str(d.litigantes)


@pytest.mark.asyncio
async def test_failed_pdf_text_still_stores_the_causa_with_null_text(db):
    await _proc(db, FakeDriver(pdf=RuntimeError("boom")), _busq(db))
    rows = db.query(DemandaPublica).filter(DemandaPublica.estado_confirmacion != CON_ABOGADO).all()
    assert len(rows) == 2 and all(r.texto_demanda is None for r in rows)


@pytest.mark.asyncio
async def test_matches_court_by_tribunal_name(db):
    c = Court(code="259", name=TRIB, region="RM", type="civil")
    db.add(c)
    db.commit()
    await _proc(db, FakeDriver(), _busq(db))
    assert {r.court_id for r in db.query(DemandaPublica).all()} == {c.id}


@pytest.mark.asyncio
async def test_existing_causas_are_linked_not_reopened(db):
    await _proc(db, FakeDriver(), _busq(db))
    drv = FakeDriver()
    b2 = _busq(db)
    await _proc(db, drv, b2)
    assert db.query(DemandaPublica).count() == 4  # 2 confirmed + 2 kept as con_abogado
    assert "C-1002-2026" not in drv.modales_abiertos and "C-1003-2026" not in drv.modales_abiertos
    assert drv.pdfs == []
    assert _linked(db, b2) == ["C-1002-2026", "C-1003-2026"]
    assert (b2.encontradas, b2.guardadas, b2.estado) == (2, 0, "lista")


@pytest.mark.asyncio
async def test_row_error_does_not_abort_the_search(db):
    b = _busq(db)
    await _proc(db, FakeDriver(fail_modal={"C-1002-2026"}), b)
    assert _roles(db) == ["C-1002-2026", "C-1003-2026"]
    assert db.query(DemandaPublica).filter_by(rol="C-1002-2026").one().estado_confirmacion == "por_confirmar"
    assert b.estado == "lista" and (b.encontradas, b.guardadas) == (2, 4)


@pytest.mark.asyncio
async def test_daily_cap_stops_the_confirmation_for_today_and_resumes_next_day(db, monkeypatch):
    """S28: the daily modal cap only stops the confirmation; the listing is already complete."""
    monkeypatch.setattr(settings, "PUBLICO_FECHA_MAX_DETALLES", 2, raising=False)
    drv = FakeDriver()
    b = _busq(db)
    r = await _proc(db, drv, b)
    assert r["tope"] is True
    assert len(drv.modales_abiertos) == 2
    assert b.estado == "lista" and b.tribunales_revisados == 1
    assert svc.detalles_usados_hoy(db, HOY) == 2
    # same day again: no budget, no modal
    drv2 = FakeDriver()
    await svc.confirmar_pendientes(db, drv2, hoy=HOY)
    assert drv2.modales_abiertos == []
    # next day: fresh budget, only the causas still por_confirmar are opened
    drv3 = FakeDriver()
    r3 = await svc.confirmar_pendientes(db, drv3, hoy=HOY + timedelta(days=1))
    assert len(drv3.modales_abiertos) == 2 and not set(drv3.modales_abiertos) & set(drv.modales_abiertos)
    assert "tope" not in r3 and svc.hay_por_confirmar(db) is False
    db.refresh(b)
    assert _linked(db, b) == _roles(db) == ["C-1002-2026", "C-1003-2026"]
    assert b.encontradas == 2 and b.guardadas == 4


@pytest.mark.asyncio
async def test_cap_counts_across_searches_in_the_same_day(db, monkeypatch):
    monkeypatch.setattr(settings, "PUBLICO_FECHA_MAX_DETALLES", 3, raising=False)
    await _proc(db, FakeDriver(), _busq(db))  # opens 4 C rows? capped at 3
    assert svc.detalles_usados_hoy(db, HOY) == 3
    assert svc.presupuesto_restante(db, HOY) == 0
    assert svc.presupuesto_restante(db, HOY + timedelta(days=1)) == 3


@pytest.mark.asyncio
async def test_resume_continues_after_the_last_revisado_tribunal(db):
    drv = FakeDriver(tribunales=[("259", TRIB), ("260", "2º"), ("261", "3º")])
    b = _busq(db, tribunales=("259", "260", "261"), tribunales_revisados=2, tribunales_total=3)
    b.estado = "en_curso"
    db.commit()
    await _listar(db, drv, b)
    assert [x[1] for x in drv.busquedas] == ["261"]
    assert b.tribunales_revisados == 3 and b.estado == "lista"


@pytest.mark.asyncio
async def test_progress_is_persisted_after_each_tribunal(db):
    seen = []

    class Spy(FakeDriver):
        async def buscar(self, corte, tribunal, desde, hasta):
            db.expire_all()
            seen.append(db.query(BusquedaPublica).one().tribunales_revisados)
            return await super().buscar(corte, tribunal, desde, hasta)

    await _listar(db, Spy(tribunales=[("259", TRIB), ("260", "2º")]), _busq(db, tribunales=("259", "260")))
    assert seen == [0, 1]


@pytest.mark.asyncio
async def test_partial_failures_never_end_lista_and_keep_last_error(db):
    class Half(FakeDriver):
        async def buscar(self, corte, tribunal, desde, hasta):
            if tribunal == "260":
                raise TimeoutError("x" * 400)
            return await super().buscar(corte, tribunal, desde, hasta)

    b = _busq(db, tribunales=("259", "260"))
    drv = Half(tribunales=[("259", TRIB), ("260", "2º")])
    for _ in range(3):
        await _proc(db, drv, b)
    assert b.estado == "incompleta" and b.tribunales_revisados == 1 and b.tribunales_fallidos == 1
    assert b.ultimo_error == "TimeoutError: " + "x" * 200


@pytest.mark.asyncio
async def test_every_search_failing_ends_incompleta_with_ultimo_error(db):
    b = _busq(db, tribunales=("259", "260"))
    drv = FakeDriver(fail_search=True)
    for _ in range(3):
        await _proc(db, drv, b)
    assert b.estado == "incompleta" and b.terminada_at is not None and b.tribunales_fallidos == 2
    assert b.ultimo_error == "RuntimeError: search failed"
    assert db.query(DemandaPublica).count() == 0


@pytest.mark.asyncio
async def test_error_text_strips_detalle_tokens(db):
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjMifQ.c2lnbmF0dXJlMTIz"

    class Bad(FakeDriver):
        async def buscar(self, *a):
            raise RuntimeError(f"fail detalle={jwt} end")

    b = _busq(db)
    await _proc(db, Bad(), b)
    assert jwt not in b.ultimo_error and b.ultimo_error.startswith("RuntimeError: fail")


# --- catalogue + queue -------------------------------------------------------------------------
def test_catalogo_vencido_when_empty_or_older_than_7_days(db):
    now = datetime(2026, 11, 30, 12)
    assert svc.catalogo_vencido(db, now) is True
    db.add(TribunalPublico(value="1", nombre="A", actualizado_at=now - timedelta(days=7)))
    db.commit()
    assert svc.catalogo_vencido(db, now) is False
    assert svc.catalogo_vencido(db, now + timedelta(seconds=1)) is True


@pytest.mark.asyncio
async def test_refrescar_catalogo_upserts_value_and_nombre_from_corte_zero(db):
    db.add(TribunalPublico(value="259", nombre="viejo", actualizado_at=datetime(2026, 1, 1)))
    db.commit()
    drv = FakeDriver(tribunales=[("259", TRIB), ("260", "2º Juzgado")])
    assert await svc.refrescar_catalogo(db, drv) == 2
    assert drv.listados == ["0"]
    assert {t.value: t.nombre for t in db.query(TribunalPublico)} == {"259": TRIB, "260": "2º Juzgado"}
    assert svc.catalogo_vencido(db) is False


@pytest.mark.asyncio
async def test_refrescar_catalogo_empty_listing_raises_and_changes_nothing(db):
    with pytest.raises(RuntimeError):
        await svc.refrescar_catalogo(db, FakeDriver(tribunales=[]))
    assert db.query(TribunalPublico).count() == 0


def test_siguiente_busqueda_is_the_oldest_active(db):
    assert svc.siguiente_busqueda(db) is None
    done = _busq(db)
    done.estado = "lista"
    a = _busq(db)
    _busq(db)
    db.commit()
    assert svc.siguiente_busqueda(db).id == a.id
