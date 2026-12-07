"""scripts/reabrir_busquedas_fallidas.py against the test DB."""
from datetime import date, datetime, timedelta

import pytest

from app.models.busqueda_publica import BusquedaPublica
from app.models.revision_publica import TribunalDiaRevisado
from app.services import pjud_busqueda_fecha as svc
from scripts import reabrir_busquedas_fallidas as rb

D, H = date(2026, 11, 1), date(2026, 11, 3)


@pytest.fixture(autouse=True)
def _sin_pausas(monkeypatch):
    """S22 pauses (60 s / 20 s) and the hourly cap must not slow these tests down."""
    from app.config import settings

    monkeypatch.setattr(settings, "PUBLICO_PAUSA_TRIBUNAL_S", 0)
    monkeypatch.setattr(settings, "PUBLICO_PAUSA_DETALLE_S", 0)
    monkeypatch.setattr(settings, "PUBLICO_MAX_ACCIONES_HORA", 0)
    from app.services import storage_service
    from tests.services.test_pjud_busqueda_fecha import FakeAlmacen

    monkeypatch.setattr(storage_service, "get_storage_backend", lambda *a, **k: FakeAlmacen())  # S27.1: never disk


def _b(db, estado="lista", **kw):
    b = BusquedaPublica(desde=D, hasta=H, tribunales=["1", "2", "3"], estado=estado, tribunales_total=3,
                        tribunales_revisados=3, ultimo_error="Page.click: Timeout", terminada_at=datetime(2026, 12, 1), **kw)
    db.add(b)
    db.commit()
    return b


def _revisado(db, trib, dias=3):
    for i in range(dias):
        db.add(TribunalDiaRevisado(tribunal_value=trib, fecha=D + timedelta(days=i), revisado_at=datetime.utcnow()))
    db.commit()


def test_dry_run_reports_and_writes_nothing(db, capsys, monkeypatch):
    b = _b(db)
    _revisado(db, "1")
    _revisado(db, "2", dias=2)  # partial range: unsure → pending
    monkeypatch.setattr(rb, "_open_session", lambda: db)
    assert rb.main(["--ids", str(b.id), "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "dry-run" in out and "1 revisados, 2 pendientes de 3" in out
    db.expire_all()
    assert b.estado == "lista" and b.ultimo_error and b.tribunales_revisados == 3


def test_apply_reopens_only_the_missing_tribunals(db):
    b = _b(db)
    _revisado(db, "1")
    res = rb.run(db, [b.id], apply=True)
    assert res[0]["ok"] == ["1"] and res[0]["fallidos"] == ["2", "3"]
    db.expire_all()
    assert (b.estado, b.tribunales_revisados, b.tribunales_fallidos, b.ultimo_error, b.terminada_at) == ("pendiente", 1, 2, None, None)
    assert b.tribunales_fallidos_detalle == {"2": {"intentos": 0, "ultimo_error": None}, "3": {"intentos": 0, "ultimo_error": None}}


@pytest.mark.asyncio
async def test_station_resumes_only_the_missing_tribunals_after_apply(db, monkeypatch):
    from tests.services.test_pjud_busqueda_fecha import FakeDriver

    monkeypatch.setattr(svc, "extraer_texto_pdf", lambda d: "T")
    b = _b(db)
    _revisado(db, "1")
    rb.run(db, [b.id], apply=True)
    drv = FakeDriver(tribunales=[("1", "a"), ("2", "b"), ("3", "c")])
    await svc.procesar_busqueda(db, drv, b, hoy=date(2026, 12, 2))
    assert [x[1] for x in drv.busquedas] == ["2", "3"]
    assert b.estado == "lista" and b.tribunales_revisados == 3


def test_active_unknown_and_complete_searches_are_left_alone(db):
    activa = _b(db, estado="en_curso")
    completa = _b(db)
    for t in "123":
        _revisado(db, t)
    res = rb.run(db, [activa.id, completa.id, 999], apply=True)
    assert [r["accion"] for r in res] == ["omitida: ya está activa", "omitida: todos los tribunales ya revisados", "no existe"]
    db.expire_all()
    assert activa.estado == "en_curso" and completa.estado == "lista"


def test_main_requires_ids_and_a_mode():
    with pytest.raises(SystemExit):
        rb.main(["--dry-run"])
    with pytest.raises(SystemExit):
        rb.main(["--ids", "1"])
