"""estacion-resiliencia S3: a full day in 12-14 h.

S3.1 pacing defaults (no daily cap by default, 90 actions/hour), S3.3 one search per date range with
per-tribunal fallback. S3.2 (PDF read later by the backfill) is replaced by causas-nuevas-sin-abogado
S29 for this feature: the confirmation never reads the PDF; a requested PDF is read right after its
modal (see test_pjud_busqueda_pdf_pedido).
"""

from datetime import date, datetime

import pytest

from app.config import settings
from app.models.busqueda_publica import BusquedaPublica
from app.models.demanda_publica import DemandaPublica
from app.models.tribunal_publico import TribunalPublico
from app.services import pjud_busqueda_fecha as svc
from tests.services.test_pjud_busqueda_fecha import HOY, TRIB, D, FakeDriver, H, almacen_en_memoria  # noqa: F401

AHORA = datetime(2026, 11, 27, 12, 30)  # 09:30 Chile


@pytest.fixture(autouse=True)
def _cfg(monkeypatch):
    monkeypatch.setattr(svc, "extraer_texto_pdf", lambda data: "TEXTO por la suma de $ 2.000.000" if data else "")
    monkeypatch.setattr(settings, "PUBLICO_FECHA_MAX_DETALLES", 0, raising=False)
    monkeypatch.setattr(settings, "PUBLICO_PAUSA_TRIBUNAL_S", 0)
    monkeypatch.setattr(settings, "PUBLICO_PAUSA_DETALLE_S", 0)
    monkeypatch.setattr(settings, "PUBLICO_MAX_ACCIONES_HORA", 0)


def _busq(db, tribunales=("259",), desde=D, hasta=H):
    b = BusquedaPublica(desde=desde, hasta=hasta, tribunales=list(tribunales), estado="pendiente")
    db.add(b)
    db.commit()
    return b


async def _listar(db, drv, b, **kw):
    """S28.1 listing phase only."""
    return await svc.procesar_busqueda(db, drv, b, hoy=HOY, **kw)


async def _proc(db, drv, b, **kw):
    """S28: the listing, then the confirmation queue, as one station run does."""
    r = await svc.procesar_busqueda(db, drv, b, hoy=HOY, **kw)
    existentes = {v for (v,) in db.query(TribunalPublico.value)}
    for v, n in drv.tribunales:
        if v not in existentes:
            db.add(TribunalPublico(value=v, nombre=n, actualizado_at=datetime.utcnow()))
    db.commit()
    c = await svc.confirmar_pendientes(db, drv, hoy=HOY, ahora=kw.get("ahora"))
    db.refresh(b)
    return {**r, "tope": bool(c.get("tope")), "confirmacion": c}


# --- S3.1 pacing -----------------------------------------------------------------------------------
def test_defaults_no_daily_cap_and_180_actions_per_hour():
    f = settings.model_fields
    assert f["PUBLICO_FECHA_MAX_DETALLES"].default == 0
    assert f["PUBLICO_MAX_ACCIONES_HORA"].default == 180
    assert f["PUBLICO_PAUSA_TRIBUNAL_S"].default == 60 and f["PUBLICO_PAUSA_DETALLE_S"].default == 10  # S35.2


def test_cap_zero_never_runs_out_however_many_modals_were_opened(db):
    for _ in range(500):
        svc._registrar_detalle(db, HOY)
    assert svc.presupuesto_restante(db, HOY) > 0


@pytest.mark.asyncio
async def test_cap_zero_search_opens_every_c_modal_and_ends_lista(db):
    for _ in range(200):
        svc._registrar_detalle(db, HOY)
    drv, b = FakeDriver(), _busq(db)
    r = await _proc(db, drv, b)
    assert r["tope"] is False and b.pausa_hasta is None
    assert sorted(drv.modales_abiertos) == ["C-1001-2026", "C-1002-2026", "C-1003-2026", "C-1004-2026"]
    assert b.estado == "lista"


@pytest.mark.asyncio
async def test_cap_zero_backfill_has_budget_and_is_never_stopped_by_the_daily_cap(db):
    db.add(TribunalPublico(value="259", nombre=TRIB, actualizado_at=datetime.utcnow()))
    db.add(DemandaPublica(rol="C-1002-2026", tribunal=TRIB, caratulado="x", fecha_ingreso=date(2026, 11, 25),
                          litigantes=[], texto_demanda="t"))
    db.commit()
    for _ in range(200):
        svc._registrar_detalle(db, HOY)
    assert svc.backfill_con_presupuesto(db, HOY, AHORA) is True
    r = await svc.completar_pendientes(db, FakeDriver(), hoy=HOY, ahora=AHORA)
    assert r["completadas"] == 1 and "tope" not in r


# --- S3.2 → S27.1: one modal per causa, its PDF read right after it --------------------------------
DOC_2 = "FAKE.JWT.DEMANDA-2"
DOC_3 = "FAKE.JWT.DEMANDA-3"


def _catalogo(db, *pares):
    for v, n in pares or (("259", TRIB),):
        db.add(TribunalPublico(value=v, nombre=n, actualizado_at=datetime.utcnow()))
    db.commit()


async def _bf(db, drv, ahora=AHORA):
    return await svc.completar_pendientes(db, drv, hoy=HOY, ahora=ahora)


def _dem(db, rol):
    db.expire_all()
    return db.query(DemandaPublica).filter_by(rol=rol).one()


@pytest.mark.asyncio
async def test_search_opens_each_causa_once_and_never_reads_its_pdf(db):
    """S29.1 (was S27.1's ``..._reads_its_pdf_inline``): one modal per causa and no PDF read."""
    drv = FakeDriver()
    await _proc(db, drv, _busq(db))
    assert drv.pdfs == []
    assert sorted(drv.modales_abiertos) == ["C-1001-2026", "C-1002-2026", "C-1003-2026", "C-1004-2026"]
    d = _dem(db, "C-1002-2026")
    assert d.pjud_doc_token == DOC_2
    assert {"rol": "DDO.", "nombre": "DEMANDADA FICTICIA TRES", "rut": "66666666-6"} in d.partes_rut
    assert len(d.partes_rut) == 4 and "66666666" not in str(d.litigantes)
    assert d.procedimiento == "Ejecutivo Obligación de Dar"  # from the modal
    assert (d.texto_demanda, d.monto, d.petitorio) == (None, None, [])
    assert d.pdf_storage_key is None


@pytest.mark.asyncio
async def test_materia_is_saved_when_the_modal_shows_it(db):
    class ConMateria(FakeDriver):
        async def abrir_detalle(self, fila):
            html = await super().abrir_detalle(fila)
            return html.replace(
                "<td><strong>Proc.:</strong>", "<td><strong>Materia:</strong> Cobro de pesos</td><td><strong>Proc.:</strong>"
            )

    await _proc(db, ConMateria(), _busq(db))
    assert _dem(db, "C-1002-2026").materia == "Cobro de pesos"


@pytest.mark.asyncio
async def test_search_spends_one_action_per_search_modal_and_pdf(db, monkeypatch):
    """Was ``..._modal_only`` (S3.2): the inline PDF read (S27.1) is counted too."""
    monkeypatch.setattr(settings, "PUBLICO_MAX_ACCIONES_HORA", 1000)
    drv = FakeDriver()
    await _proc(db, drv, _busq(db), ahora=AHORA)
    assert svc.acciones_usadas_hora(db, AHORA) == len(drv.busquedas) + len(drv.modales_abiertos) + len(drv.pdfs)


@pytest.mark.asyncio
async def test_search_fills_the_structure_from_the_pdf_text(db, monkeypatch):
    """Was ``test_backfill_fills_...`` (S3.2): the structure comes from a requested PDF (S29.3)."""
    from tests.services.test_pjud_busqueda_fecha import FIX, _proc_con_pdf

    texto = (FIX / "demanda_texto_completo.txt").read_text(encoding="utf-8")
    monkeypatch.setattr(svc, "extraer_texto_pdf", lambda data: texto)
    await _proc_con_pdf(db, FakeDriver(), _busq(db))
    d = _dem(db, "C-1002-2026")
    assert d.procedimiento == "Ejecutivo Obligación de Dar"
    assert d.materia == "Cobro de pagaré" and d.documento_codigo == "DOC-2026-0001"
    assert [i["titulo"] for i in d.petitorio][:2] == ["EN LO PRINCIPAL", "PRIMER OTROSÍ"]
    assert d.monto == 1000000 and "Recuerda que te puedes comunicar" not in d.texto_demanda


@pytest.mark.asyncio
async def test_failed_reopen_keeps_the_row_pending_and_brakes_after_three(db):
    """Kept from S3.2: a failing tribunal+day search leaves rows pending; 3 failures stop the run.

    S29.1: a row lacking only its PDF is work once its PDF is requested (S29.3)."""
    _catalogo(db)
    for i, rol in enumerate(("C-2001-2026", "C-2002-2026", "C-2003-2026", "C-2004-2026")):
        db.add(DemandaPublica(rol=rol, tribunal=TRIB, caratulado="x", fecha_ingreso=date(2026, 11, 20 + i),
                              litigantes=[], partes_rut=[{"rol": "DDO.", "nombre": "N", "rut": "1-9"}],
                              pdf_solicitado_at=datetime(2026, 11, 27, 10, i)))
    db.commit()
    drv = FakeDriver(fail_search=True)
    r = await _bf(db, drv)
    assert r["fallos"] == 3 and len(drv.busquedas) == 3  # the 4th day is left for the next run
    assert {d.pdf_storage_key for d in db.query(DemandaPublica)} == {None}


@pytest.mark.asyncio
async def test_export_and_viewer_work_with_rows_without_a_stored_pdf(db, client):
    """Was ``..._modal_only_rows``: such rows (PDF unreadable at search time) still export and open.

    S33.2 supersedes the S31 assertions (URL PDF / MONTO / NOMBRE DEMANDADO): the export now has only
    ROL, FECHA, CARATULADO and TRIBUNAL, every cell text, one row per C causa."""
    import hashlib

    from app.models.busqueda_publica import BusquedaPublica as BP
    from app.models.public_link_token import PublicLinkToken

    tok = "tok-secret-value-for-tests"
    db.add(PublicLinkToken(purpose="demandas_publicas", token_hash=hashlib.sha256(tok.encode()).hexdigest()))
    db.commit()
    await _proc(db, FakeDriver(pdf=None), _busq(db))
    b = db.query(BP).one()
    r = client.get(f"/api/v1/publico/demandas/{tok}/export?busqueda_id={b.id}")
    assert r.status_code == 200
    items = r.json()["items"]
    assert items and all(list(i) == ["ROL", "FECHA", "CARATULADO", "TRIBUNAL"] for i in items)
    assert all(i["ROL"].startswith("C-") and i["FECHA"] and i["TRIBUNAL"] for i in items)
    d = _dem(db, "C-1002-2026")
    v = client.get(f"/api/v1/publico/demandas/{tok}/{d.id}")
    assert v.status_code == 200 and v.json()["petitorio"] == [] and v.json()["texto_demanda"] is None


# --- S3.3 one search per date range (corte "Todos", no tribunal), per-tribunal fallback -----------
TRIB2 = "2º Juzgado Civil de Santiago"
CATALOGO = (("259", TRIB), ("260", TRIB2), ("261", "3º Juzgado Civil de Santiago"))


class Unica(FakeDriver):
    """``buscar_todos`` answers rows of two tribunals (the third has none), or refuses."""

    def __init__(self, *, refuse: "BaseException | None" = None, filas=None, **kw):
        super().__init__(**kw)
        self.refuse = refuse
        self.filas_todos = filas
        self.todos: list[tuple] = []

    async def buscar(self, corte, tribunal, desde, hasta):
        """Per-tribunal answers carry that tribunal's catalogue name (as PJUD does)."""
        from dataclasses import replace

        nombre = dict(CATALOGO).get(tribunal, TRIB)
        return [replace(r, tribunal=nombre) for r in await super().buscar(corte, tribunal, desde, hasta)]

    async def buscar_todos(self, desde, hasta):
        self.todos.append((desde, hasta))
        if self.refuse is not None:
            raise self.refuse
        from dataclasses import replace

        filas = self.filas_todos
        if filas is None:
            filas = self.rows + [replace(r, tribunal=TRIB2) for r in self.rows]
        return [r for r in filas if r.fecha is None or desde <= r.fecha <= hasta]


def _todos(db, desde=D, hasta=H):
    _catalogo(db, *CATALOGO)
    return _busq(db, tribunales=("todos",), desde=desde, hasta=hasta)


def _por_tribunal(db):
    return sorted((d.rol, d.tribunal) for d in db.query(DemandaPublica))


def _confirmadas(db):
    """S28.2: causas confirmed sin abogado (``con_abogado`` ones stay in the DB, never shown)."""
    return sorted(
        (d.rol, d.tribunal) for d in db.query(DemandaPublica).filter_by(estado_confirmacion="confirmada_sin_abogado")
    )


def _unica_registrada(db, b):
    from app.models.busqueda_fecha_run import BusquedaFechaRun

    vistos = {}
    for (cont,) in db.query(BusquedaFechaRun.contadores):
        vistos.update((cont or {}).get("busqueda_unica") or {})
    return vistos.get(str(b.id))


@pytest.mark.asyncio
async def test_single_search_reviews_every_tribunal_and_confirms_c_causas_without_their_pdf(db):
    from app.models.revision_publica import TribunalDiaRevisado

    b = _todos(db)
    drv = Unica()
    r = await _listar(db, drv, b)
    assert drv.todos == [(D, H)] and drv.busquedas == [] and drv.modales_abiertos == []  # S28.1: no modal
    assert (b.estado, b.tribunales_total, b.tribunales_revisados, b.tribunales_fallidos) == ("lista", 3, 3, 0)
    assert (b.encontradas, b.guardadas) == (8, 8) and b.terminada_at is not None
    assert {(t.tribunal_value, t.fecha) for t in db.query(TribunalDiaRevisado)} == {
        (v, date(2026, 11, d)) for v, _ in CATALOGO for d in (24, 25, 26)
    }
    assert r["busqueda_unica"] is True and _unica_registrada(db, b) is True
    c = await svc.confirmar_pendientes(db, drv, hoy=HOY)  # S28.2: one search per tribunal, then its modals
    assert [x[1] for x in drv.busquedas] == ["259", "260"] and drv.pdfs == []  # S29.1: no PDF read
    assert _confirmadas(db) == sorted(
        [("C-1002-2026", TRIB), ("C-1003-2026", TRIB), ("C-1002-2026", TRIB2), ("C-1003-2026", TRIB2)]
    )
    assert "E-967-2026" not in drv.modales_abiertos and "V-77-2026" not in drv.modales_abiertos
    db.refresh(b)
    assert b.encontradas == 4 and c["confirmadas"] == 4 and c["con_abogado"] == 4


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "refuse",
    [RuntimeError("PJUD rejected the search: Debe seleccionar un tribunal"), TimeoutError("Timeout 30000ms exceeded")],
)
async def test_refused_single_search_falls_back_to_the_tribunal_loop_without_loss(db, refuse):
    b = _todos(db)
    drv = Unica(refuse=refuse)
    r = await _listar(db, drv, b)
    assert len(drv.todos) == 1
    assert [x[1] for x in drv.busquedas] == ["259", "260", "261"]
    assert (b.estado, b.tribunales_revisados, b.tribunales_fallidos) == ("lista", 3, 0)
    assert ("C-1002-2026", TRIB) in _por_tribunal(db)
    assert r["busqueda_unica"] is False and _unica_registrada(db, b) is False
    assert b.ultimo_error is None


def _filas(n, tribunales=(TRIB, TRIB2)):
    from app.scrapper.pjud.publico_fecha import FilaResultado

    return [
        FilaResultado(rol=f"E-{i}-2026", fecha=date(2026, 11, 25), caratulado="x",
                      tribunal=tribunales[i % len(tribunales)], detalle=f"t{i}")
        for i in range(n)
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "filas",
    [_filas(100), _filas(1000), _filas(0), _filas(7, tribunales=(TRIB,))],
    ids=["round-100", "round-1000", "empty", "one-tribunal"],
)
async def test_suspicious_single_result_is_treated_as_refused(db, filas):
    b = _todos(db)
    drv = Unica(filas=filas)
    r = await _listar(db, drv, b)
    assert len(drv.todos) == 1 and [x[1] for x in drv.busquedas] == ["259", "260", "261"]
    assert r["busqueda_unica"] is False and b.estado == "lista"


@pytest.mark.asyncio
async def test_a_refused_single_search_is_not_retried_when_the_search_resumes(db, monkeypatch):
    monkeypatch.setattr(settings, "PUBLICO_MAX_ACCIONES_HORA", 2)
    b = _todos(db)
    drv = Unica(refuse=RuntimeError("PJUD rejected the search: x"))
    r = await svc.procesar_busqueda(db, drv, b, hoy=HOY, ahora=AHORA)
    assert r.get("tope_hora") is True and len(drv.todos) == 1 and len(drv.busquedas) == 1
    monkeypatch.setattr(settings, "PUBLICO_MAX_ACCIONES_HORA", 0)
    await svc.procesar_busqueda(db, drv, b, hoy=HOY, ahora=datetime(2026, 11, 27, 13, 0))
    assert len(drv.todos) == 1 and b.estado == "lista" and b.tribunales_revisados == 3


@pytest.mark.asyncio
async def test_single_search_lists_in_one_action_and_the_confirmation_resumes_after_the_hourly_pause(db, monkeypatch):
    """Was ``..._resumes_with_a_new_single_search...``: S28 the listing costs one action, so it never
    needs a second single search; the confirmation re-searches each tribunal right before its modals."""
    monkeypatch.setattr(settings, "PUBLICO_MAX_ACCIONES_HORA", 3)
    b = _todos(db)
    drv = Unica()
    r = await svc.procesar_busqueda(db, drv, b, hoy=HOY, ahora=AHORA)
    assert "tope_hora" not in r and b.estado == "lista" and len(drv.todos) == 1
    c = await svc.confirmar_pendientes(db, drv, hoy=HOY, ahora=AHORA)
    assert c.get("tope_hora") is True and len(drv.modales_abiertos) == 1
    monkeypatch.setattr(settings, "PUBLICO_MAX_ACCIONES_HORA", 0)
    await svc.confirmar_pendientes(db, drv, hoy=HOY, ahora=datetime(2026, 11, 27, 13, 0))
    assert len(drv.todos) == 1 and svc.hay_por_confirmar(db) is False
    assert len(_confirmadas(db)) == 4


@pytest.mark.asyncio
async def test_hourly_budget_spent_before_the_single_search_pauses_without_trying(db, monkeypatch):
    from app.models.busqueda_fecha_run import BusquedaFechaRun

    monkeypatch.setattr(settings, "PUBLICO_MAX_ACCIONES_HORA", 1)
    db.add(BusquedaFechaRun(fecha=HOY, corte="0", status="done", started_at=AHORA,
                            contadores={"acciones_por_hora": {"2026-11-27T09": 1}}))
    db.commit()
    b = _todos(db)
    drv = Unica()
    r = await svc.procesar_busqueda(db, drv, b, hoy=HOY, ahora=AHORA)
    assert r.get("tope_hora") is True and drv.todos == [] and drv.busquedas == []
    assert _unica_registrada(db, b) is None and b.pausa_hasta == datetime(2026, 11, 27, 13, 0)


@pytest.mark.asyncio
async def test_pjud_block_on_the_single_search_propagates_and_is_not_a_refusal(db):
    from app.scrapper.pjud.exceptions import PJUDBlockedError

    b = _todos(db)
    drv = Unica(refuse=PJUDBlockedError("La URL solicitada ha sido rechazada"))
    with pytest.raises(PJUDBlockedError):
        await _listar(db, drv, b)
    assert drv.busquedas == [] and _unica_registrada(db, b) is None


@pytest.mark.asyncio
async def test_specific_tribunals_never_use_the_single_search(db):
    _catalogo(db, *CATALOGO)
    drv = Unica()
    r = await _listar(db, drv, _busq(db, tribunales=("259", "260")))
    assert drv.todos == [] and [x[1] for x in drv.busquedas] == ["259", "260"]
    assert r["busqueda_unica"] is False


@pytest.mark.asyncio
async def test_single_search_skips_days_closed_for_every_tribunal(db):
    from app.models.revision_publica import TribunalDiaRevisado

    b = _todos(db)
    for v, _ in CATALOGO:
        db.add(TribunalDiaRevisado(tribunal_value=v, fecha=D, revisado_at=datetime.utcnow()))
    db.commit()
    drv = Unica()
    await svc.procesar_busqueda(db, drv, b, hoy=date(2026, 12, 10))
    assert drv.todos == [(date(2026, 11, 25), H)]
    assert "C-1004-2026" not in drv.modales_abiertos  # its day (24) came from the cache
    assert b.estado == "lista" and b.tribunales_revisados == 3


@pytest.mark.asyncio
async def test_daily_cap_never_stops_the_single_search_and_the_confirmation_resumes_next_day(db, monkeypatch):
    """Was ``..._daily_cap_during_the_single_search_pauses_until_midnight...``: S28.1 the listing opens
    no modal; the daily cap stops the confirmation, which goes on the next Chile day."""
    monkeypatch.setattr(settings, "PUBLICO_FECHA_MAX_DETALLES", 2, raising=False)
    b = _todos(db)
    drv = Unica()
    r = await svc.procesar_busqueda(db, drv, b, hoy=HOY, ahora=AHORA)
    assert r["tope"] is False and b.estado == "lista" and b.pausa_hasta is None
    c = await svc.confirmar_pendientes(db, drv, hoy=HOY, ahora=AHORA)
    assert c["tope"] is True and len(drv.modales_abiertos) == 2
    monkeypatch.setattr(settings, "PUBLICO_FECHA_MAX_DETALLES", 0, raising=False)
    await svc.confirmar_pendientes(db, drv, hoy=date(2026, 11, 28), ahora=datetime(2026, 11, 28, 3, 0))
    assert len(drv.todos) == 1 and svc.hay_por_confirmar(db) is False
    assert len(_confirmadas(db)) == 4
