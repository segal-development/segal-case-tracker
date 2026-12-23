"""Tests for GET /api/sysgal/v1/movimientos."""

import hashlib
from datetime import timedelta

from app.api.sysgal.movimientos import _encode_cursor, _previous_chilean_day_bounds
from app.models.case import Case
from app.models.case_litigante import CaseLitigante
from app.models.court import Court
from app.models.document import Document
from app.models.lawyer import Lawyer
from app.models.movement import Movement
from app.models.sysgal_api_key import SysgalApiKey
from app.models.sysgal_causa import SysgalCausa
from app.services.storage_service import GCSStorageBackend


URL = "/api/sysgal/v1/movimientos"
VALID_KEY = "sysgal-movimientos-key"


def _seed_key(db):
    db.add(
        SysgalApiKey(
            label="movimientos-test",
            key_hash=hashlib.sha256(VALID_KEY.encode()).hexdigest(),
            is_active=True,
        )
    )
    db.commit()


def _auth():
    return {"X-API-Key": VALID_KEY}


def _seed(db):
    start, end, target = _previous_chilean_day_bounds()
    lawyer = Lawyer(rut="16021492-9", name="Firm")
    court = Court(code="MOV1", name="Juzgado de prueba", region="RM", type="civil")
    db.add_all([lawyer, court])
    db.commit()

    case = Case(
        lawyer_id=lawyer.id,
        court_id=court.id,
        rol="C-123-2026",
        status="active",
        plaintiff="BANCO",
        defendant="CLIENTE",
    )
    db.add(case)
    db.commit()
    db.add(
        CaseLitigante(
            case_id=case.id,
            participante="DDO.",
            rut="18.765.432-1",
            persona_type="NATURAL",
            nombre="CLIENTE",
            natural_key="mov-client",
        )
    )

    yesterday_early = Movement(
        case_id=case.id,
        stage="Discusión",
        procedure="Ingreso",
        description="Primer movimiento detectado ayer",
        folio="1",
        movement_date=start - timedelta(days=30),
        created_at=start + timedelta(minutes=1),
    )
    yesterday_late = Movement(
        case_id=case.id,
        stage="Prueba",
        procedure="Resolución",
        description="Segundo movimiento detectado ayer",
        folio="2",
        movement_date=start - timedelta(days=20),
        created_at=end - timedelta(minutes=1),
        document_url="https://pjud.example/directo.pdf",
    )
    outside = Movement(
        case_id=case.id,
        description="Detectado hoy, no debe aparecer",
        movement_date=end,
        created_at=end + timedelta(minutes=1),
    )
    db.add_all([yesterday_early, yesterday_late, outside])
    db.commit()

    db.add_all(
        [
            Document(
                case_id=case.id,
                movement_id=yesterday_early.id,
                filename="resolucion.pdf",
                pjud_url="https://pjud.example/resolucion.pdf",
                gcs_path="gs://bucket/resolucion.pdf",
                status="stored",
            ),
            Document(
                case_id=case.id,
                movement_id=yesterday_late.id,
                filename="otra.pdf",
                pjud_url="https://pjud.example/otra.pdf",
                gcs_path="gs://bucket/otra.pdf",
                status="stored",
            ),
        ]
    )
    db.commit()
    return target


def test_requires_sysgal_api_key(client, db):
    _seed(db)
    assert client.get(URL).status_code == 401


def test_returns_only_movements_detected_yesterday_with_case_client_and_document(client, db):
    _seed_key(db)
    target = _seed(db)

    response = client.get(URL, headers=_auth())

    assert response.status_code == 200
    payload = response.json()
    assert payload["fecha_deteccion"] == target
    assert payload["total"] == 2
    assert payload["page"] == 1
    assert payload["per_page"] == 100
    assert payload["next_cursor"]
    assert payload["has_more"] is False
    assert [item["folio"] for item in payload["items"]] == ["2", "1"]
    assert all(item["rol"] == "C-123-2026" for item in payload["items"])
    assert all(item["rut_cliente"] == "18765432-1" for item in payload["items"])

    latest, earliest = payload["items"]
    assert latest["documento_url"] == "https://pjud.example/directo.pdf"
    assert latest["documento_ruta"] == "gs://bucket/otra.pdf"
    assert earliest["documento_url"] == "https://pjud.example/resolucion.pdf"
    assert earliest["documento_ruta"] == "gs://bucket/resolucion.pdf"

    resumed = client.get(
        URL, params={"desde": payload["next_cursor"]}, headers=_auth()
    )
    assert resumed.status_code == 200
    assert resumed.json()["total"] == 1
    assert resumed.json()["items"][0]["descripcion"] == "Detectado hoy, no debe aparecer"


def test_pagination_is_applied_bounded_and_reports_real_total(client, db):
    _seed_key(db)
    _seed(db)

    response = client.get(URL, params={"page": 1, "per_page": 1}, headers=_auth())
    assert response.status_code == 200
    assert response.json()["total"] == 2
    assert response.json()["page"] == 1
    assert response.json()["per_page"] == 1
    assert response.json()["has_more"] is True
    assert response.json()["next_cursor"] is None
    assert len(response.json()["items"]) == 1

    second_page = client.get(
        URL, params={"page": 2, "per_page": 1}, headers=_auth()
    )
    assert second_page.status_code == 200
    assert second_page.json()["total"] == 2
    assert second_page.json()["page"] == 2
    assert second_page.json()["has_more"] is False
    assert second_page.json()["next_cursor"]
    assert second_page.json()["items"][0]["folio"] == "1"

    assert client.get(URL, params={"page": 0}, headers=_auth()).status_code == 422
    assert client.get(URL, params={"per_page": 0}, headers=_auth()).status_code == 422
    assert client.get(URL, params={"per_page": 1001}, headers=_auth()).status_code == 422


def test_cursor_resumes_after_exact_timestamp_and_recovers_later_days(client, db):
    _seed_key(db)
    _seed(db)
    movements = db.query(Movement).order_by(Movement.created_at, Movement.id).all()
    first, second, today = movements

    # Same timestamp exercises the id tiebreaker: only ids after the cursor
    # are returned, even when their created_at values are equal.
    second.created_at = first.created_at
    db.commit()
    cursor = _encode_cursor(first.created_at, first.id)

    response = client.get(
        URL, params={"desde": cursor, "per_page": 1}, headers=_auth()
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["fecha_deteccion"] is None
    assert payload["total"] == 2
    assert payload["has_more"] is True
    assert payload["items"][0]["movimiento_id"] == second.id
    assert payload["next_cursor"]

    resumed = client.get(
        URL,
        params={"desde": payload["next_cursor"], "per_page": 10},
        headers=_auth(),
    )
    assert resumed.status_code == 200
    assert resumed.json()["total"] == 1
    assert resumed.json()["has_more"] is False
    assert resumed.json()["items"][0]["movimiento_id"] == today.id


def test_invalid_cursor_returns_422(client, db):
    _seed_key(db)
    _seed(db)
    response = client.get(URL, params={"desde": "no-es-un-cursor"}, headers=_auth())
    assert response.status_code == 422
    assert response.json()["detail"] == "Cursor 'desde' inválido"


def test_document_url_requires_key_and_signs_only_registered_path(client, db, monkeypatch):
    _seed_key(db)
    _seed(db)
    from app.api.sysgal import movimientos

    monkeypatch.setattr(movimientos.settings, "DOC_STORAGE_BACKEND", "gcs")
    monkeypatch.setattr(movimientos.settings, "GCS_BUCKET", "bucket")
    monkeypatch.setattr(movimientos.settings, "GCS_SIGNED_URL_TTL", 300)
    signed = []

    def sign(_self, key, expires_s):
        signed.append((key, expires_s))
        return "https://storage.example/signed"

    monkeypatch.setattr(GCSStorageBackend, "signed_url", sign)
    url = "/api/sysgal/v1/documentos/url"
    ruta = "gs://bucket/resolucion.pdf"
    assert client.get(url, params={"ruta": ruta}).status_code == 401
    response = client.get(url, params={"ruta": ruta}, headers=_auth())
    assert response.status_code == 200
    assert response.json() == {
        "url": "https://storage.example/signed", "expira_en_segundos": 300
    }
    assert signed == [("resolucion.pdf", 300)]
    assert client.get(url, params={"ruta": "gs://bucket/otro.pdf"}, headers=_auth()).status_code == 404
    assert len(signed) == 1


# ---------------------------------------------------------------------------
# Feed for the Sysgal MCP (odd/tasks/feed-movimientos-sysgal.md, S1-S4)
# ---------------------------------------------------------------------------

MARK = "…[truncado]"


def _movements(db):
    return db.query(Movement).order_by(Movement.created_at, Movement.id).all()


def _activation_cursor(db):
    """The cursor Sysgal builds by hand: activation time with id 0."""
    first = _movements(db)[0]
    return _encode_cursor(first.created_at - timedelta(minutes=5), 0)


def _second_case(db, rol="C-456-2026", procedure=None):
    lawyer = db.query(Lawyer).first()
    court = db.query(Court).first()
    case = Case(lawyer_id=lawyer.id, court_id=court.id, rol=rol, status="active", procedure=procedure)
    db.add(case)
    db.commit()
    return case


def _causa(db, sysgal_id, case_id, eliminada=False, rut_cliente=None):
    db.add(
        SysgalCausa(
            sysgal_id=sysgal_id,
            rol="C-1-2026",
            rol_norm="C-1-2026",
            tribunal="Juzgado",
            case_id=case_id,
            eliminada=eliminada,
            rut_cliente=rut_cliente,
        )
    )
    db.commit()


def test_sysgal_causa_id_present_when_case_linked_and_null_otherwise(client, db):
    _seed_key(db)
    _seed(db)
    early, late, _today = _movements(db)
    _causa(db, 777, early.case_id)
    other = _second_case(db)
    _causa(db, 999, other.id, eliminada=True)  # deleted in Sysgal: not a link
    db.add(
        Movement(
            case_id=other.id,
            description="Otra causa sin vínculo",
            movement_date=early.movement_date,
            created_at=early.created_at + timedelta(seconds=1),
        )
    )
    db.commit()

    response = client.get(URL, headers=_auth())

    assert response.status_code == 200
    by_case = {
        (item["causa_id"], item["sysgal_causa_id"]) for item in response.json()["items"]
    }
    assert by_case == {(early.case_id, 777), (other.id, None)}


def test_texto_truncated_with_mark_and_null_without_text(client, db):
    _seed_key(db)
    _seed(db)
    early, late, today = _movements(db)
    case_id = early.case_id
    docs = {d.movement_id: d for d in db.query(Document).all()}
    docs[early.id].texto = "a" * 25_000
    docs[late.id].texto = ""  # scanned PDF: empty text
    exact = Movement(
        case_id=case_id,
        description="Texto de largo exacto",
        movement_date=early.movement_date,
        created_at=early.created_at + timedelta(seconds=1),
    )
    joined = Movement(
        case_id=case_id,
        description="Dos documentos",
        movement_date=early.movement_date,
        created_at=early.created_at + timedelta(seconds=2),
    )
    pending = Movement(
        case_id=case_id,
        description="Documento no descargado",
        movement_date=early.movement_date,
        created_at=early.created_at + timedelta(seconds=3),
    )
    db.add_all([exact, joined, pending])
    db.commit()
    db.add_all(
        [
            Document(case_id=case_id, movement_id=exact.id, status="stored", texto="b" * 20_000),
            Document(case_id=case_id, movement_id=joined.id, status="stored", texto="uno"),
            Document(case_id=case_id, movement_id=joined.id, status="stored", texto="dos"),
            Document(case_id=case_id, movement_id=pending.id, status="pending"),
        ]
    )
    db.commit()

    response = client.get(
        URL,
        params={"cursor": "actualizado", "desde": _activation_cursor(db)},
        headers=_auth(),
    )

    assert response.status_code == 200
    texts = {item["movimiento_id"]: item["texto"] for item in response.json()["items"]}
    assert len(texts[early.id]) == 20_000
    assert texts[early.id] == "a" * (20_000 - len(MARK)) + MARK
    assert texts[exact.id] == "b" * 20_000
    assert texts[joined.id] == "uno\n\ndos"
    assert texts[late.id] is None
    assert texts[pending.id] is None
    assert texts[today.id] is None  # no document at all


def test_actualizado_cursor_replays_item_once_when_its_text_arrives(client, db):
    _seed_key(db)
    _seed(db)
    early, late, today = _movements(db)
    params = {"cursor": "actualizado", "desde": _activation_cursor(db)}

    first = client.get(URL, params=params, headers=_auth())
    assert first.status_code == 200
    assert [i["movimiento_id"] for i in first.json()["items"]] == [
        early.id, late.id, today.id
    ]
    assert all(i["texto"] is None for i in first.json()["items"])
    cursor = first.json()["next_cursor"]

    idle = client.get(URL, params={**params, "desde": cursor}, headers=_auth())
    assert idle.json()["items"] == []

    # The text of the early movement arrives after it was served.
    doc = db.query(Document).filter(Document.movement_id == early.id).one()
    doc.texto = "Texto extraído"
    early.actualizado_at = today.created_at + timedelta(minutes=5)
    db.commit()

    replay = client.get(URL, params={**params, "desde": cursor}, headers=_auth())
    assert replay.status_code == 200
    assert replay.json()["total"] == 1
    assert [(i["movimiento_id"], i["texto"]) for i in replay.json()["items"]] == [
        (early.id, "Texto extraído")
    ]
    cursor = replay.json()["next_cursor"]
    assert cursor

    after = client.get(URL, params={**params, "desde": cursor}, headers=_auth())
    assert after.status_code == 200
    assert after.json()["total"] == 0
    assert after.json()["items"] == []


def test_actualizado_cursor_requires_desde_and_rejects_unknown_mode(client, db):
    _seed_key(db)
    _seed(db)
    missing = client.get(URL, params={"cursor": "actualizado"}, headers=_auth())
    assert missing.status_code == 422
    assert missing.json()["detail"] == "cursor=actualizado requiere 'desde'"
    assert client.get(
        URL, params={"cursor": "otro", "desde": _activation_cursor(db)}, headers=_auth()
    ).status_code == 422


def test_without_cursor_param_text_updates_do_not_change_old_feed(client, db):
    """PRESERVE: old clients keep the (created_at, id) item set and order."""
    _seed_key(db)
    _seed(db)
    early, late, today = _movements(db)
    early.actualizado_at = today.created_at + timedelta(minutes=5)
    db.commit()

    daily = client.get(URL, headers=_auth())
    assert daily.status_code == 200
    assert [i["movimiento_id"] for i in daily.json()["items"]] == [late.id, early.id]
    assert daily.json()["next_cursor"] == _encode_cursor(late.created_at, late.id)

    resumed = client.get(
        URL, params={"desde": _encode_cursor(early.created_at, early.id)}, headers=_auth()
    )
    assert resumed.status_code == 200
    assert [i["movimiento_id"] for i in resumed.json()["items"]] == [late.id, today.id]
    assert resumed.json()["next_cursor"] == _encode_cursor(today.created_at, today.id)


def test_page_holds_up_to_200_items(client, db):
    _seed_key(db)
    _seed(db)
    early = _movements(db)[0]
    db.add_all(
        Movement(
            case_id=early.case_id,
            description=f"Movimiento {n}",
            movement_date=early.movement_date,
            created_at=early.created_at + timedelta(seconds=n),
        )
        for n in range(1, 201)
    )
    db.commit()
    params = {"cursor": "actualizado", "desde": _activation_cursor(db), "per_page": 200}

    response = client.get(URL, params=params, headers=_auth())

    assert response.status_code == 200
    assert response.json()["per_page"] == 200
    assert response.json()["total"] == 203
    assert len(response.json()["items"]) == 200
    assert response.json()["has_more"] is True
    rest = client.get(
        URL, params={**params, "desde": response.json()["next_cursor"]}, headers=_auth()
    )
    assert len(rest.json()["items"]) == 3
    assert client.get(URL, params={**params, "per_page": 1001}, headers=_auth()).status_code == 422


def test_actualizado_cursor_still_requires_api_key(client, db):
    """PRESERVE: X-API-Key is still required with the new parameter."""
    _seed_key(db)
    _seed(db)
    params = {"cursor": "actualizado", "desde": _activation_cursor(db)}
    assert client.get(URL, params=params).status_code == 401
    assert client.get(URL, params=params, headers={"X-API-Key": "mala"}).status_code == 401


def _count_selects(client, params):
    from sqlalchemy import event

    from tests.conftest import engine

    count = {"n": 0}

    def listener(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            count["n"] += 1

    event.listen(engine, "before_cursor_execute", listener)
    try:
        response = client.get(URL, params=params, headers=_auth())
    finally:
        event.remove(engine, "before_cursor_execute", listener)
    assert response.status_code == 200
    return count["n"], len(response.json()["items"])


def _add_linked_movements(db, n, offset):
    early = _movements(db)[0]
    for i in range(n):
        case = _second_case(db, rol=f"C-{offset + i}-2026")
        _causa(db, 5000 + offset + i, case.id)
        movement = Movement(
            case_id=case.id,
            description="Con texto",
            movement_date=early.movement_date,
            created_at=early.created_at + timedelta(seconds=offset + i + 1),
        )
        db.add(movement)
        db.commit()
        db.add(Document(case_id=case.id, movement_id=movement.id, status="stored", texto="t"))
        db.commit()


def test_select_count_is_bounded_per_page(client, db):
    _seed_key(db)
    _seed(db)
    _add_linked_movements(db, 2, offset=0)
    params = {"cursor": "actualizado", "desde": _activation_cursor(db), "per_page": 200}
    small_queries, small_items = _count_selects(client, params)

    _add_linked_movements(db, 15, offset=100)
    large_queries, large_items = _count_selects(client, params)

    assert large_items == small_items + 15
    assert large_queries == small_queries


# --- S7: rule-based resumen ----------------------------------------------------

_T1_ITEM_KEYS = {
    "movimiento_id", "fecha_movimiento", "encontrado_at", "etapa", "tramite",
    "descripcion", "folio", "causa_id", "rol", "caratulado", "rut_cliente",
    "documento_url", "documento_ruta", "sysgal_causa_id", "texto",
}


def test_items_carry_stored_resumen_and_null_when_not_computed(client, db):
    _seed_key(db)
    _seed(db)
    early, late, today = _movements(db)
    early.resumen = (
        "Resolución — Mero trámite (folio 1)\n"
        "A lo principal, como se pide; al otrosí, téngase presente."
    )
    db.commit()

    response = client.get(
        URL,
        params={"cursor": "actualizado", "desde": _activation_cursor(db)},
        headers=_auth(),
    )

    assert response.status_code == 200
    resumenes = {i["movimiento_id"]: i["resumen"] for i in response.json()["items"]}
    assert resumenes == {early.id: early.resumen, late.id: None, today.id: None}


def test_default_feed_unchanged_except_new_resumen_field(client, db):
    """PRESERVE: the no-cursor feed keeps its items, order and fields; it only adds resumen."""
    _seed_key(db)
    _seed(db)
    early, late, _today = _movements(db)
    late.resumen = "Resolución — Segundo movimiento detectado ayer (folio 2, etapa Prueba)"
    db.commit()

    response = client.get(URL, headers=_auth())

    assert response.status_code == 200
    items = response.json()["items"]
    assert [i["movimiento_id"] for i in items] == [late.id, early.id]
    assert all(set(i) == _T1_ITEM_KEYS | {"resumen", "es_historial", "motivo_reemision"} for i in items)
    assert [i["resumen"] for i in items] == [late.resumen, None]


# --- S8: history is not delivered as new movements -----------------------------


def test_actualizado_cursor_excludes_historial_and_cursor_still_advances(client, db):
    _seed_key(db)
    _seed(db)
    early, late, today = _movements(db)
    late.es_historial = True
    db.commit()
    params = {"cursor": "actualizado", "desde": _activation_cursor(db)}

    first = client.get(URL, params=params, headers=_auth())

    assert first.status_code == 200
    body = first.json()
    assert body["total"] == 2
    assert [(i["movimiento_id"], i["es_historial"]) for i in body["items"]] == [
        (early.id, False), (today.id, False)
    ]
    assert body["next_cursor"] == _encode_cursor(today.created_at, today.id)

    # A historial row stored after the cursor never shows up, not even in the count.
    db.add(
        Movement(
            case_id=early.case_id,
            description="Historia de una causa recién incorporada",
            movement_date=early.movement_date,
            created_at=today.created_at + timedelta(minutes=1),
            es_historial=True,
        )
    )
    db.commit()
    idle = client.get(URL, params={**params, "desde": body["next_cursor"]}, headers=_auth())
    assert idle.status_code == 200
    assert idle.json()["total"] == 0
    assert idle.json()["items"] == []


def test_default_feed_keeps_historial_rows_with_the_field(client, db):
    _seed_key(db)
    _seed(db)
    early, late, _today = _movements(db)
    late.es_historial = True
    db.commit()

    response = client.get(URL, headers=_auth())

    assert response.status_code == 200
    assert response.json()["total"] == 2
    assert [(i["movimiento_id"], i["es_historial"]) for i in response.json()["items"]] == [
        (late.id, True), (early.id, False)
    ]


def _ddo(db, case_id, rut):
    db.add(CaseLitigante(case_id=case_id, participante="DDO.", rut=rut, persona_type="NATURAL",
                         nombre="CLIENTE", natural_key=f"ddo-{case_id}-{rut}"))
    db.commit()


def test_unlinked_cuaderno_inherits_sysgal_causa_id_of_its_linked_sibling(client, db):
    """A second cuaderno (same ROL, same court, another Case row) of a linked causa carries the
    sibling's sysgal_causa_id: Sysgal links one Case per causa (17/12, three such causas)."""
    _seed_key(db)
    _seed(db)
    early, _late, _today = _movements(db)
    principal = db.get(Case, early.case_id)
    _causa(db, 777, principal.id, rut_cliente="187654321")
    # same ROL, same (first) court, another cuaderno (uq_cases_identity keys on procedure)
    cuaderno = _second_case(db, rol=principal.rol, procedure="Apremio")
    _ddo(db, cuaderno.id, "18.765.432-1")  # same client as the linked principal
    db.add(
        Movement(
            case_id=cuaderno.id, description="Movimiento del otro cuaderno",
            movement_date=early.movement_date, created_at=early.created_at + timedelta(seconds=1),
        )
    )
    db.commit()

    response = client.get(URL, headers=_auth())

    by_case = {(i["causa_id"], i["sysgal_causa_id"]) for i in response.json()["items"]}
    assert (cuaderno.id, 777) in by_case


def test_unlinked_case_with_ambiguous_or_no_linked_sibling_stays_null(client, db):
    """PRESERVE: no guessing. Two linked siblings with different causas, or none, gives null."""
    _seed_key(db)
    _seed(db)
    early, _late, _today = _movements(db)
    principal = db.get(Case, early.case_id)
    otro = _second_case(db, rol=principal.rol, procedure="Apremio")
    _causa(db, 777, principal.id)
    _causa(db, 778, otro.id)
    tercero = _second_case(db, rol=principal.rol, procedure="Tercería")
    solo = _second_case(db, rol="C-999-2026")
    for case in (tercero, solo):
        db.add(
            Movement(
                case_id=case.id, description=f"Sin vínculo {case.id}",
                movement_date=early.movement_date, created_at=early.created_at + timedelta(seconds=2),
            )
        )
    db.commit()

    response = client.get(URL, headers=_auth())

    by_case = {(i["causa_id"], i["sysgal_causa_id"]) for i in response.json()["items"]}
    assert (tercero.id, None) in by_case and (solo.id, None) in by_case


def test_unlinked_cuaderno_with_another_client_rut_stays_null(client, db):
    """Sysgal 17/12: C-1325-2022 has a linked sibling but another client RUT -> do not link."""
    _seed_key(db)
    _seed(db)
    early, _late, _today = _movements(db)
    principal = db.get(Case, early.case_id)
    _causa(db, 777, principal.id)
    cuaderno = _second_case(db, rol=principal.rol, procedure="Apremio")
    _ddo(db, cuaderno.id, "11.111.111-1")
    db.add(
        Movement(
            case_id=cuaderno.id, description="Otro cliente, mismo ROL",
            movement_date=early.movement_date, created_at=early.created_at + timedelta(seconds=1),
        )
    )
    db.commit()

    response = client.get(URL, headers=_auth())

    by_case = {(i["causa_id"], i["sysgal_causa_id"]) for i in response.json()["items"]}
    assert (cuaderno.id, None) in by_case


def test_cuaderno_not_linked_when_sysgal_causa_rut_differs_even_if_case_ruts_match(client, db):
    """Sysgal 17/12, C-1325-2022: both CASE cuadernos share a client RUT, but Sysgal's causa has
    another RUT -> the unlinked cuaderno must stay null (compare against Sysgal's causa)."""
    _seed_key(db)
    _seed(db)
    early, _late, _today = _movements(db)
    principal = db.get(Case, early.case_id)
    _causa(db, 777, principal.id, rut_cliente="124797330")
    cuaderno = _second_case(db, rol=principal.rol, procedure="Apremio")
    _ddo(db, cuaderno.id, "18.765.432-1")  # same RUT as the principal in CASE
    db.add(
        Movement(
            case_id=cuaderno.id, description="Mismo RUT en CASE, otro en Sysgal",
            movement_date=early.movement_date, created_at=early.created_at + timedelta(seconds=1),
        )
    )
    db.commit()

    response = client.get(URL, headers=_auth())

    by_case = {(i["causa_id"], i["sysgal_causa_id"]) for i in response.json()["items"]}
    assert (cuaderno.id, None) in by_case



class _CausasClient:
    """Fake Sysgal client for the causas sync: no usuarios, the given causas."""

    def __init__(self, causas):
        self._causas = list(causas)

    def usuarios(self):
        return []

    def iter_causas(self, **_kwargs):
        yield from self._causas


def test_actualizado_cursor_serves_movements_again_when_their_causa_gains_its_link(client, db):
    """S10: movements served "sin causa" come back with ``sysgal_causa_id`` once the sync links the causa."""
    from typing import cast

    from app.services import app_settings
    from app.services.sysgal_causas import sync_sysgal_causas
    from app.services.sysgal_client import SysgalCausaDTO, SysgalClient

    _seed_key(db)
    _seed(db)
    early, late, today = _movements(db)
    activation = early.created_at - timedelta(hours=1)
    app_settings.set_text(db, app_settings.KEY_SYSGAL_FEED_DESDE, activation.isoformat() + "+00:00")
    db.commit()
    app_settings.clear_sysgal_feed_desde_cache()
    try:
        params = {"cursor": "actualizado", "desde": _activation_cursor(db)}
        first = client.get(URL, params=params, headers=_auth())
        assert first.status_code == 200
        assert {(i["movimiento_id"], i["sysgal_causa_id"]) for i in first.json()["items"]} == {
            (early.id, None), (late.id, None), (today.id, None)
        }
        cursor = first.json()["next_cursor"]
        assert client.get(URL, params={**params, "desde": cursor}, headers=_auth()).json()["items"] == []

        causa = SysgalCausaDTO(sysgal_id=116704, rol="C-123-2026", tribunal="Juzgado de prueba",
                               estado="activa")
        stats = sync_sysgal_causas(db, cast(SysgalClient, _CausasClient([causa])), full=True)
        assert stats["reemitidos"] == 3

        replay = client.get(URL, params={**params, "desde": cursor}, headers=_auth())
    finally:
        app_settings.clear_sysgal_feed_desde_cache()

    assert replay.status_code == 200
    assert replay.json()["total"] == 3
    assert {
        (i["movimiento_id"], i["sysgal_causa_id"], i["motivo_reemision"]) for i in replay.json()["items"]
    } == {
        (early.id, 116704, "gana_causa"), (late.id, 116704, "gana_causa"), (today.id, 116704, "gana_causa")
    }


def test_actualizado_cursor_serves_movements_again_with_pierde_causa_when_their_causa_loses_its_link(
    client, db
):
    """S11: X -> null. Sysgal deletes the trámite only because the replay carries "pierde_causa"."""
    from typing import cast

    from app.services import app_settings
    from app.services.sysgal_causas import sync_sysgal_causas
    from app.services.sysgal_client import SysgalCausaDTO, SysgalClient

    _seed_key(db)
    _seed(db)
    early, late, today = _movements(db)
    db.add(SysgalCausa(sysgal_id=116704, rol="C-123-2026", rol_norm="C-123-2026", tribunal="Juzgado de prueba",
                       case_id=early.case_id, eliminada=False, estado="activa"))
    activation = early.created_at - timedelta(hours=1)
    app_settings.set_text(db, app_settings.KEY_SYSGAL_FEED_DESDE, activation.isoformat() + "+00:00")
    db.commit()
    app_settings.clear_sysgal_feed_desde_cache()
    try:
        params = {"cursor": "actualizado", "desde": _activation_cursor(db)}
        first = client.get(URL, params=params, headers=_auth())
        assert first.status_code == 200
        assert {
            (i["movimiento_id"], i["sysgal_causa_id"], i["motivo_reemision"]) for i in first.json()["items"]
        } == {(early.id, 116704, None), (late.id, 116704, None), (today.id, 116704, None)}
        cursor = first.json()["next_cursor"]

        # Sysgal corrected the causa's ROL: no CASE case matches it any more.
        causa = SysgalCausaDTO(sysgal_id=116704, rol="C-999-2026", tribunal="Juzgado de prueba",
                               estado="activa")
        stats = sync_sysgal_causas(db, cast(SysgalClient, _CausasClient([causa])), full=True)
        assert (stats["reemitidos"], stats["reemitidos_pierde"]) == (0, 3)

        replay = client.get(URL, params={**params, "desde": cursor}, headers=_auth())
    finally:
        app_settings.clear_sysgal_feed_desde_cache()

    assert replay.status_code == 200
    assert replay.json()["total"] == 3
    assert {
        (i["movimiento_id"], i["sysgal_causa_id"], i["motivo_reemision"]) for i in replay.json()["items"]
    } == {(early.id, None, "pierde_causa"), (late.id, None, "pierde_causa"), (today.id, None, "pierde_causa")}


def test_items_carry_the_stored_motivo_reemision(client, db):
    """S11.1: served as stored, in both feed modes; null on a first emission."""
    _seed_key(db)
    _seed(db)
    early, late, today = _movements(db)
    early.motivo_reemision = "pierde_causa"
    late.motivo_reemision = "gana_causa"
    db.commit()

    by_update = client.get(URL, params={"cursor": "actualizado", "desde": _activation_cursor(db)}, headers=_auth())
    default = client.get(URL, headers=_auth())

    expected = {early.id: "pierde_causa", late.id: "gana_causa", today.id: None}
    assert {i["movimiento_id"]: i["motivo_reemision"] for i in by_update.json()["items"]} == expected
    assert {i["movimiento_id"]: i["motivo_reemision"] for i in default.json()["items"]} == {
        early.id: "pierde_causa", late.id: "gana_causa"
    }
