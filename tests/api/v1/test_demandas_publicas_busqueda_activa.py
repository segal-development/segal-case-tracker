"""S32.3 PUT /{token}/busquedas/{id}/activa and S32.5 ``activa`` + ``progreso`` on the busqueda object."""
import hashlib
from datetime import date, datetime

import pytest

from app.api.deps import PROCURADOR_ALLOWED
from app.models.busqueda_publica import BusquedaPublica, BusquedaPublicaDemanda
from app.models.demanda_publica import CON_ABOGADO, CONFIRMADA, POR_CONFIRMAR, DemandaPublica
from app.models.public_link_token import PublicLinkToken
from app.models.tribunal_publico import TribunalPublico

BASE = "/api/v1/publico/demandas/"
TOKEN = "tok-secret-value-for-tests"  # noqa: S105 — fake link token
INVALID = {"detail": "Link no válido."}
TRIB = "1º Juzgado Civil de Santiago"
ACTIVA = "/busquedas/{id}/activa"
TERMINADA = "La búsqueda ya está completa: no le quedan causas por confirmar ni PDF por traer."


@pytest.fixture
def link(db):
    row = PublicLinkToken(purpose="demandas_publicas", token_hash=hashlib.sha256(TOKEN.encode()).hexdigest())
    db.add(row)
    db.commit()
    return row


@pytest.fixture(autouse=True)
def catalogo(db):
    db.add(TribunalPublico(value="259", nombre=TRIB, actualizado_at=datetime(2026, 11, 29, 8, 0)))
    db.commit()


def _busqueda(db, creada, estado="lista"):
    b = BusquedaPublica(desde=date(2026, 11, 1), hasta=date(2026, 11, 2), tribunales=["259"], estado=estado,
                        creada_at=creada)
    db.add(b)
    db.commit()
    return b


def _dem(db, b, rol, estado, clave=None):
    d = DemandaPublica(rol=rol, tribunal=TRIB, caratulado="A / B", fecha_ingreso=date(2026, 11, 1), litigantes=[],
                       estado_confirmacion=estado, pdf_storage_key=clave)
    db.add(d)
    db.flush()
    db.add(BusquedaPublicaDemanda(busqueda_id=b.id, demanda_id=d.id))
    db.commit()
    return d


def _headers_ok(r):
    assert r.headers["x-robots-tag"] == "noindex, nofollow"
    assert r.headers["cache-control"] == "no-store"


def _items(client):
    return {i["id"]: i for i in client.get(BASE + TOKEN + "/busquedas").json()["items"]}


def _dos(db):
    """A (older) and B (newer), both with work."""
    a = _busqueda(db, datetime(2026, 11, 20, 10, 0))
    b = _busqueda(db, datetime(2026, 11, 25, 10, 0))
    _dem(db, a, "C-1-2026", POR_CONFIRMAR)
    _dem(db, b, "C-2-2026", POR_CONFIRMAR)
    return a, b


# --- S32.5 activa + progreso ---------------------------------------------------------------------
def test_list_and_detail_show_the_active_search_and_its_progress(client, db, link):
    a, b = _dos(db)
    _dem(db, a, "C-3-2026", CONFIRMADA, clave="demandas-publicas/3.pdf")  # done
    _dem(db, a, "C-4-2026", CONFIRMADA)  # confirmed, PDF pending
    _dem(db, a, "C-5-2026", CONFIRMADA, clave="")  # PDF unreadable: done
    _dem(db, a, "C-6-2026", POR_CONFIRMAR, clave="")  # no disponible: done
    _dem(db, a, "C-7-2026", CON_ABOGADO, clave="")  # reviewed, with a lawyer: done
    items = _items(client)
    assert (items[a.id]["activa"], items[b.id]["activa"]) == (True, False)
    assert items[a.id]["progreso"] == {"total": 6, "confirmadas": 3, "con_pdf": 1, "pendientes": 2}
    assert items[b.id]["progreso"] == {"total": 1, "confirmadas": 0, "con_pdf": 0, "pendientes": 1}
    actual = client.get(BASE + TOKEN + "/busquedas/actual").json()  # the newest search
    assert actual["id"] == b.id and actual["activa"] is False and actual["progreso"]["pendientes"] == 1


def test_no_search_is_active_when_none_has_work(client, db, link):
    a = _busqueda(db, datetime(2026, 11, 20, 10, 0))
    _dem(db, a, "C-3-2026", CONFIRMADA, clave="demandas-publicas/3.pdf")
    item = _items(client)[a.id]
    assert item["activa"] is False
    assert item["progreso"] == {"total": 1, "confirmadas": 1, "con_pdf": 1, "pendientes": 0}


# --- S32.3 PUT /activa -----------------------------------------------------------------------------
def test_put_chooses_the_active_search(client, db, link):
    a, b = _dos(db)
    r = client.put(BASE + TOKEN + ACTIVA.format(id=b.id))
    assert r.status_code == 200
    _headers_ok(r)
    assert r.json()["id"] == b.id and r.json()["activa"] is True
    items = _items(client)
    assert (items[a.id]["activa"], items[b.id]["activa"]) == (False, True)
    r = client.put(BASE + TOKEN + ACTIVA.format(id=a.id))  # a new choice replaces the previous one
    assert r.status_code == 200 and r.json()["activa"] is True
    db.expire_all()
    assert db.get(BusquedaPublica, a.id).activa_elegida_at is not None
    assert db.get(BusquedaPublica, b.id).activa_elegida_at is None


def test_put_unknown_search_is_404(client, db, link):
    r = client.put(BASE + TOKEN + ACTIVA.format(id=999))
    assert r.status_code == 404 and r.json() == {"detail": "Búsqueda no encontrada."}
    _headers_ok(r)


def test_put_finished_search_is_409_and_changes_nothing(client, db, link):
    a, _b = _dos(db)
    hecha = _busqueda(db, datetime(2026, 11, 10, 10, 0))
    _dem(db, hecha, "C-3-2026", CONFIRMADA, clave="demandas-publicas/3.pdf")
    r = client.put(BASE + TOKEN + ACTIVA.format(id=hecha.id))
    assert r.status_code == 409 and r.json() == {"detail": TERMINADA}
    _headers_ok(r)
    db.expire_all()
    assert db.get(BusquedaPublica, hecha.id).activa_elegida_at is None
    assert _items(client)[a.id]["activa"] is True


def test_put_a_search_still_listing_is_accepted(client, db, link):
    b = _busqueda(db, datetime(2026, 11, 25, 10, 0), estado="en_curso")  # nothing listed yet
    r = client.put(BASE + TOKEN + ACTIVA.format(id=b.id))
    assert r.status_code == 200


def test_put_with_a_bad_link_is_404(client, db, link):
    a, _b = _dos(db)
    r = client.put(BASE + "nope" + ACTIVA.format(id=a.id))
    assert r.status_code == 404 and r.json() == INVALID
    _headers_ok(r)
    db.expire_all()
    assert db.get(BusquedaPublica, a.id).activa_elegida_at is None


def test_put_activa_route_is_allow_listed():
    assert ("PUT", "/publico/demandas/{token}/busquedas/{busqueda_id}/activa") in PROCURADOR_ALLOWED


# --- PRESERVE ------------------------------------------------------------------------------------
def test_preserve_the_causa_list_of_a_search_is_not_changed_by_the_choice(client, db, link):
    a, b = _dos(db)
    antes = client.get(BASE + TOKEN, params={"busqueda_id": b.id}).json()
    client.put(BASE + TOKEN + ACTIVA.format(id=b.id))
    assert client.get(BASE + TOKEN, params={"busqueda_id": b.id}).json() == antes
    assert [i["rol"] for i in antes["items"]] == ["C-2-2026"]


def test_with_the_pdf_switch_off_a_confirmed_search_has_nothing_pending(client, db, link):
    """S32.6: at 0 a confirmed causa without a PDF is not pending; a search all confirmed is finished."""
    from app.services import app_settings

    a = _busqueda(db, datetime(2026, 11, 20, 10, 0))
    _dem(db, a, "C-4-2026", CONFIRMADA)  # confirmed, no PDF
    assert _items(client)[a.id]["progreso"]["pendientes"] == 1
    app_settings.set_int(db, app_settings.KEY_DEMANDAS_PDF_AUTOMATICO, 0)
    db.commit()
    item = _items(client)[a.id]
    assert item["activa"] is False
    assert item["progreso"] == {"total": 1, "confirmadas": 1, "con_pdf": 0, "pendientes": 0}
    r = client.put(BASE + TOKEN + ACTIVA.format(id=a.id))
    assert r.status_code == 409 and r.json() == {"detail": TERMINADA}


def _con_partes(db, d, partes):
    d.partes_rut = partes
    db.commit()


def test_progreso_pendientes_excludes_rows_marked_with_empty_partes_rut(client, db, link):
    """B1: ``partes_rut == []`` is a done marker the station never retries, so it is not pending."""
    a = _busqueda(db, datetime(2026, 11, 20, 10, 0))
    _con_partes(db, _dem(db, a, "C-1-2026", CONFIRMADA), [])  # confirmed, no PDF, marked
    _con_partes(db, _dem(db, a, "C-2-2026", POR_CONFIRMAR), [])  # candidate marked
    item = _items(client)[a.id]
    assert item["progreso"] == {"total": 2, "confirmadas": 1, "con_pdf": 0, "pendientes": 0}
    assert item["activa"] is False
    r = client.put(BASE + TOKEN + ACTIVA.format(id=a.id))
    assert r.status_code == 409 and r.json() == {"detail": TERMINADA}


def test_preserve_progreso_counts_rows_in_backoff_and_rows_lacking_ruts_as_pending(client, db, link):
    a = _busqueda(db, datetime(2026, 11, 20, 10, 0))
    d1 = _dem(db, a, "C-1-2026", CONFIRMADA)  # partes_rut NULL: still to complete
    d2 = _dem(db, a, "C-2-2026", POR_CONFIRMAR)
    d1.pdf_intentos, d1.pdf_reintento_at = 1, datetime(2100, 1, 1)
    d2.confirmacion_intentos, d2.confirmacion_reintento_at = 1, datetime(2100, 1, 1)
    _con_partes(db, _dem(db, a, "C-3-2026", CONFIRMADA, clave="demandas-publicas/3.pdf"), [])
    db.commit()
    assert _items(client)[a.id]["progreso"] == {"total": 3, "confirmadas": 2, "con_pdf": 1, "pendientes": 2}
