"""S5 — reconciliation by tribunal on every verified PJUD fetch (consulta or Mis Causas).

A case's stored litigantes and movements that are absent from a verified, complete detail are
foreign (left by a fetch of a same-ROL case of another court). They are backed up and removed
when the switch ``reconciliar_por_tribunal`` is "on"; by default (dry run) only counted.
"""

from datetime import date, datetime

import pytest

from app.models.alert import Alert
from app.models.case import Case
from app.models.case_deadline import CaseDeadline
from app.models.case_litigante import CaseLitigante
from app.models.court import Court
from app.models.document import Document
from app.models.hito import Hito, HitoTipo
from app.models.lawyer import Lawyer
from app.models.movement import Movement
from app.models.reconciliacion_respaldo import ReconciliacionConteo, ReconciliacionRespaldo
from app.models.sysgal_incorporacion import SysgalIncorporacion
from app.scrapper.pjud.base import PJUDCase, PJUDCaseDetail, PJUDLitigante, PJUDMovement
from app.services import app_settings, reconciliacion_tribunal
from app.services.sync_service import litigante_natural_key

ROL = "C-10221-2026"
COURT = "15º Juzgado Civil de Santiago"
OTHER_COURT = "17º Juzgado Civil de Santiago"
FIRM_RUT = "12345678-5"
SWITCH = "reconciliar_por_tribunal"

OWN_LITS = [
    PJUDLitigante("DTE.", "96509660-4", "JURIDICA", "CAR S.A."),
    PJUDLitigante("DDO.", "15111222-3", "NATURAL", "LARA"),
]
FOREIGN_LIT = PJUDLitigante("DDO.", "9876543-2", "NATURAL", "BALLADARES")


def _mov(folio: int, day: int, text: str = "") -> PJUDMovement:
    return PJUDMovement(
        folio=str(folio),
        fecha=f"{day:02d}/01/2026",
        tipo_tramite="Resolución",
        descripcion=text or f"Movimiento propio {folio}",
        etapa="Discusión",
    )


OWN_MOVS = [_mov(i, i + 4) for i in range(1, 5)]  # 05/01 .. 08/01
FOREIGN_MOV = _mov(9, 28, "Resolución de la causa ajena")  # newest: drives last_movement_at


@pytest.fixture
def seeded(db, monkeypatch):
    return seed_case(db, monkeypatch)


def seed_case(db, monkeypatch):
    """A lawyer and case C-10221-2026 of the 15º Juzgado Civil (document downloads off)."""
    from app.config import settings

    monkeypatch.setattr(settings, "DOC_DOWNLOAD_ENABLED", False)
    lawyer = Lawyer(rut=FIRM_RUT, name="Firma", is_active=True)
    court = Court(code="C-15", name=COURT, region="RM", type="civil", pjud_corte=90)
    db.add_all([lawyer, court])
    db.flush()
    case = Case(
        lawyer_id=lawyer.id,
        court_id=court.id,
        rol=ROL,
        competencia="civil",
        status="active",
        filed_at=datetime(2026, 1, 5),
    )
    db.add(case)
    db.commit()
    return lawyer, case


def _store_lit(db, case, lit) -> CaseLitigante:
    row = CaseLitigante(
        case_id=case.id,
        participante=lit.participante,
        rut=lit.rut,
        persona_type=lit.persona_type,
        nombre=lit.nombre,
        natural_key=litigante_natural_key(lit),
    )
    db.add(row)
    db.flush()
    return row


def _store_mov(db, case, mov) -> Movement:
    row = Movement(
        case_id=case.id,
        folio=mov.folio,
        description=mov.descripcion,
        procedure=mov.tipo_tramite,
        stage=mov.etapa,
        movement_date=datetime.strptime(mov.fecha, "%d/%m/%Y"),
    )
    db.add(row)
    db.flush()
    return row


def _store(db, case, lits, movs) -> dict:
    stored = {
        "lits": [_store_lit(db, case, lit) for lit in lits],
        "movs": [_store_mov(db, case, mov) for mov in movs],
    }
    case.last_movement_at = max(m.movement_date for m in stored["movs"])
    db.commit()
    return stored


def _detail(lits, movs, *, tribunal=COURT, rol=ROL, cuadernos=None) -> PJUDCaseDetail:
    return PJUDCaseDetail(
        case=PJUDCase(rol=rol, tribunal=tribunal, caratulado="CAR S.A./LARA", fecha_ingreso="05/01/2026"),
        movements=list(movs),
        litigantes=list(lits),
        cuadernos=list(cuadernos or []),
    )


class _ConsultaScraper:
    def __init__(self, detail):
        self.detail = detail
        self._panel_loaded = False

    async def consulta_by_rol(self, session, rol, corte, tribunal="0", court_name=None):
        return self.detail


class _MisCausasScraper:
    def __init__(self, detail):
        self.detail = detail
        self._panel_loaded = False

    async def get_case_detail(self, session, case_token):
        return self.detail


async def _consulta(db, lawyer, case, detail) -> None:
    from app.services.sync_service import sync_via_consulta

    _, _, reserved, errors = await sync_via_consulta(db, lawyer, _ConsultaScraper(detail), object(), [case])
    assert (reserved, errors) == (0, 0)


async def _mis_causas(db, lawyer, detail) -> None:
    from app.services.sync_service import detect_and_sync_movements

    api_case = PJUDCase(rol=ROL, tribunal=COURT, caratulado="CAR S.A./LARA", fecha_ingreso="05/01/2026", case_token="tok")
    _, _, errors = await detect_and_sync_movements(
        db, _MisCausasScraper(detail), object(), lawyer.id, [api_case], selected_cases=[api_case]
    )
    assert errors == []


def _switch(db, value: str) -> None:
    app_settings.set_text(db, SWITCH, value)
    db.commit()


def _state(db, case) -> dict:
    db.expire_all()
    return {
        "lits": sorted(r.nombre for r in db.query(CaseLitigante).filter_by(case_id=case.id)),
        "movs": sorted((m.folio, m.description) for m in db.query(Movement).filter_by(case_id=case.id)),
    }


def _names(lits) -> list:
    return sorted(lit.nombre for lit in lits)


def _keys(movs) -> list:
    return sorted((m.folio, m.descripcion) for m in movs)


def _backups(db, case) -> list:
    return db.query(ReconciliacionRespaldo).filter_by(case_id=case.id).order_by(ReconciliacionRespaldo.id).all()


def _conteo(db, case):
    return db.query(ReconciliacionConteo).filter_by(case_id=case.id).one_or_none()


# ---------------------------------------------------------------------------
# S5.1 — removal with backup, only of rows absent from the verified detail
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s5_1_on_removes_absent_litigante_and_movement_backing_them_up(db, seeded):
    lawyer, case = seeded
    stored = _store(db, case, OWN_LITS + [FOREIGN_LIT], OWN_MOVS + [FOREIGN_MOV])
    foreign_lit_id, foreign_mov_id = stored["lits"][-1].id, stored["movs"][-1].id
    _switch(db, "on")

    await _consulta(db, lawyer, case, _detail(OWN_LITS, OWN_MOVS))

    assert _state(db, case) == {"lits": _names(OWN_LITS), "movs": _keys(OWN_MOVS)}
    backups = _backups(db, case)
    assert [(b.tabla, b.fila_id, b.motivo) for b in backups] == [
        ("case_litigantes", foreign_lit_id, "ausente_en_detalle"),
        ("movements", foreign_mov_id, "ausente_en_detalle"),
    ]
    assert all(b.created_at is not None for b in backups)
    lit_data, mov_data = backups[0].datos, backups[1].datos
    assert (lit_data["id"], lit_data["case_id"], lit_data["nombre"], lit_data["rut"]) == (
        foreign_lit_id, case.id, "BALLADARES", "9876543-2",
    )
    assert (mov_data["folio"], mov_data["description"], mov_data["movement_date"]) == (
        "9", "Resolución de la causa ajena", "2026-01-28T00:00:00",
    )
    conteo = _conteo(db, case)
    assert (conteo.modo, conteo.litigantes, conteo.movimientos, conteo.frenado) == ("on", 1, 1, False)


@pytest.mark.asyncio
async def test_s5_1_mis_causas_fetch_reconciles_too(db, seeded):
    lawyer, case = seeded
    _store(db, case, OWN_LITS + [FOREIGN_LIT], OWN_MOVS + [FOREIGN_MOV])
    _switch(db, "on")

    await _mis_causas(db, lawyer, _detail(OWN_LITS, OWN_MOVS))

    assert _state(db, case) == {"lits": _names(OWN_LITS), "movs": _keys(OWN_MOVS)}
    assert [(b.tabla, b.motivo) for b in _backups(db, case)] == [
        ("case_litigantes", "ausente_en_detalle"),
        ("movements", "ausente_en_detalle"),
    ]


# ---------------------------------------------------------------------------
# S5.2 — dry run is the default: nothing deleted, counts recorded
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [None, "dry_run", "si", "ON please"])
async def test_s5_2_dry_run_keeps_every_row_and_records_the_counts(db, seeded, value):
    lawyer, case = seeded
    _store(db, case, OWN_LITS + [FOREIGN_LIT], OWN_MOVS + [FOREIGN_MOV])
    if value is not None:
        _switch(db, value)
    before = _state(db, case)

    await _consulta(db, lawyer, case, _detail(OWN_LITS, OWN_MOVS))
    await _consulta(db, lawyer, case, _detail(OWN_LITS, OWN_MOVS))  # a 2nd fetch does not add up

    assert _state(db, case) == before
    assert _backups(db, case) == []
    conteo = _conteo(db, case)
    assert (conteo.modo, conteo.litigantes, conteo.movimientos, conteo.dependientes, conteo.frenado) == (
        "dry_run", 1, 1, 0, False,
    )
    resumen = reconciliacion_tribunal.resumen(db)
    assert resumen["modo"] == "dry_run"
    assert resumen["total"]["dry_run"] == {"casos": 1, "litigantes": 1, "movimientos": 1, "dependientes": 0}
    assert resumen["total"]["on"] == {"casos": 0, "litigantes": 0, "movimientos": 0, "dependientes": 0}
    assert resumen["casos_frenados"] == []


@pytest.mark.asyncio
async def test_s5_2_dry_run_counts_dependents_without_touching_them(db, seeded):
    lawyer, case = seeded
    stored = _store(db, case, OWN_LITS, OWN_MOVS + [FOREIGN_MOV])
    foreign = stored["movs"][-1]
    db.add(Alert(lawyer_id=lawyer.id, case_id=case.id, movement_id=foreign.id, type="new_movement", title="t"))
    db.commit()

    await _consulta(db, lawyer, case, _detail(OWN_LITS, OWN_MOVS))

    assert db.query(Alert).filter_by(movement_id=foreign.id).count() == 1
    conteo = _conteo(db, case)
    assert (conteo.modo, conteo.movimientos, conteo.dependientes) == ("dry_run", 1, 1)


# ---------------------------------------------------------------------------
# S5.3 — incorporated cases first in the detail rotation (one shot, idempotent)
# ---------------------------------------------------------------------------


def _incorporated(db, case, n: int) -> None:
    db.add(SysgalIncorporacion(sysgal_causa_id=n, estado="incorporada", case_id=case.id if case else None))


def test_s5_3_prioritizing_incorporated_cases_is_one_shot_and_idempotent(db, seeded):
    lawyer, case = seeded
    checked = datetime(2026, 12, 1, 10, 0)
    other = Case(lawyer_id=lawyer.id, court_id=case.court_id, rol="C-1-2026", competencia="civil")
    plain = Case(lawyer_id=lawyer.id, court_id=case.court_id, rol="C-2-2026", competencia="civil")
    db.add_all([other, plain])
    db.flush()
    for c in (case, other, plain):
        c.last_detail_checked_at = checked
    _incorporated(db, case, 1)
    _incorporated(db, other, 2)
    _incorporated(db, None, 3)  # incorporation without a case yet
    db.commit()

    first = reconciliacion_tribunal.priorizar_incorporadas(db)
    db.commit()
    db.expire_all()
    assert first == {"priorizadas": 2, "ya_aplicada": False}
    assert (case.last_detail_checked_at, other.last_detail_checked_at) == (None, None)
    assert plain.last_detail_checked_at == checked

    case.last_detail_checked_at = checked  # the rotation reached it since
    db.commit()
    second = reconciliacion_tribunal.priorizar_incorporadas(db)
    db.commit()
    db.expire_all()
    assert second == {"priorizadas": 0, "ya_aplicada": True}
    assert case.last_detail_checked_at == checked
    assert other.last_detail_checked_at is None
    assert plain.last_detail_checked_at == checked


# ---------------------------------------------------------------------------
# S5.4 — safety brake
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s5_4_brake_when_more_than_half_of_the_movements_would_go(db, seeded):
    lawyer, case = seeded
    _store(db, case, OWN_LITS + [FOREIGN_LIT], OWN_MOVS)
    _switch(db, "on")
    before = _state(db, case)

    await _consulta(db, lawyer, case, _detail(OWN_LITS, OWN_MOVS[:1]))  # 3 of 4 absent

    assert _state(db, case) == before  # not even the foreign litigante goes
    assert _backups(db, case) == []
    conteo = _conteo(db, case)
    assert (conteo.frenado, conteo.motivo_freno, conteo.litigantes, conteo.movimientos) == (
        True, "movimientos", 1, 3,
    )
    resumen = reconciliacion_tribunal.resumen(db)
    assert resumen["casos_frenados"] == [case.id]
    assert resumen["total"]["on"]["casos"] == 0


@pytest.mark.asyncio
async def test_s5_4_exactly_half_of_the_movements_is_not_braked(db, seeded):
    lawyer, case = seeded
    _store(db, case, OWN_LITS, OWN_MOVS)
    _switch(db, "on")

    await _consulta(db, lawyer, case, _detail(OWN_LITS, OWN_MOVS[:2]))  # 2 of 4 absent

    assert _state(db, case)["movs"] == _keys(OWN_MOVS[:2])
    assert _conteo(db, case).frenado is False


@pytest.mark.asyncio
async def test_s5_4_brake_when_all_litigantes_would_go(db, seeded):
    lawyer, case = seeded
    _store(db, case, OWN_LITS, OWN_MOVS + [FOREIGN_MOV])
    _switch(db, "on")
    before = _state(db, case)

    await _consulta(db, lawyer, case, _detail([FOREIGN_LIT], OWN_MOVS))  # every stored litigante absent

    after = _state(db, case)
    assert after["movs"] == before["movs"]  # the foreign movement stays too
    assert set(before["lits"]) <= set(after["lits"])  # nothing removed (the new one is inserted)
    assert _backups(db, case) == []
    conteo = _conteo(db, case)
    assert (conteo.frenado, conteo.motivo_freno) == (True, "litigantes")


# ---------------------------------------------------------------------------
# S5.5 — dependent alerts, plazos and documents; recompute afterwards
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s5_5_dependents_of_a_removed_movement_leave_no_orphans(db, seeded, monkeypatch):
    lawyer, case = seeded
    stored = _store(db, case, OWN_LITS, OWN_MOVS + [FOREIGN_MOV])
    own, foreign = stored["movs"][0], stored["movs"][-1]
    own_alert = Alert(lawyer_id=lawyer.id, case_id=case.id, movement_id=own.id, type="new_movement", title="own")
    mov_alert = Alert(lawyer_id=lawyer.id, case_id=case.id, movement_id=foreign.id, type="new_movement", title="x")
    doc = Document(case_id=case.id, movement_id=foreign.id, doc_type="resolution", status="pending")
    engine_plazo = CaseDeadline(
        case_id=case.id, deadline_type="excepciones_8d", due_date=date(2026, 2, 9),
        triggered_at=date(2026, 1, 28), status="active", source_movement_id=foreign.id,
    )
    manual_plazo = CaseDeadline(
        case_id=case.id, deadline_type="manual_x", due_date=date(2026, 2, 9),
        triggered_at=date(2026, 1, 28), status="active", source_movement_id=foreign.id, is_manual=True,
    )
    verdict_plazo = CaseDeadline(
        case_id=case.id, deadline_type="manual_y", due_date=date(2026, 1, 20), triggered_at=date(2026, 1, 6),
        status="superseded", verdict="cumplido", verdict_movement_id=foreign.id, is_manual=True,
    )
    db.add_all([own_alert, mov_alert, doc, engine_plazo, manual_plazo, verdict_plazo])
    db.flush()
    escalado = Alert(
        lawyer_id=lawyer.id, case_id=case.id, entity_type="plazo_fatal_escalado",
        entity_id=engine_plazo.id, type="plazo_fatal_escalado", title="esc",
    )
    db.add(escalado)
    db.commit()
    ids = {k: o.id for k, o in {
        "own_alert": own_alert, "mov_alert": mov_alert, "doc": doc, "engine": engine_plazo,
        "manual": manual_plazo, "verdict": verdict_plazo, "escalado": escalado,
    }.items()}
    _switch(db, "on")

    from app.services import sync_service

    seen_at_recompute: list = []
    real_recompute = sync_service._maybe_recompute_deadlines

    def _spy(db_, case_, **kw):
        seen_at_recompute.append(sorted(m.folio for m in db_.query(Movement).filter_by(case_id=case_.id)))
        return real_recompute(db_, case_, **kw)

    monkeypatch.setattr(sync_service, "_maybe_recompute_deadlines", _spy)

    await _consulta(db, lawyer, case, _detail(OWN_LITS, OWN_MOVS))

    db.expire_all()
    assert db.query(Alert).filter(Alert.movement_id == foreign.id).count() == 0
    assert db.query(CaseDeadline).filter(
        (CaseDeadline.source_movement_id == foreign.id) | (CaseDeadline.verdict_movement_id == foreign.id)
    ).count() == 0
    assert db.query(Document).filter(Document.movement_id == foreign.id).count() == 0
    assert db.get(Alert, ids["own_alert"]) is not None
    assert db.get(Alert, ids["escalado"]) is None
    assert db.get(CaseDeadline, ids["engine"]) is None
    assert db.get(CaseDeadline, ids["manual"]).source_movement_id is None  # human work kept
    assert db.get(CaseDeadline, ids["verdict"]).verdict == "cumplido"
    assert {(b.tabla, b.fila_id, b.motivo) for b in _backups(db, case)} == {
        ("movements", foreign.id, "ausente_en_detalle"),
        ("alerts", ids["mov_alert"], "depende_de_movimiento"),
        ("documents", ids["doc"], "depende_de_movimiento"),
        ("case_deadlines", ids["engine"], "depende_de_movimiento"),
        ("alerts", ids["escalado"], "depende_de_plazo"),
        # S6.4: the human plazos keep living; their previous links are backed up.
        ("case_deadlines", ids["manual"], "vinculo_movimiento"),
        ("case_deadlines", ids["verdict"], "vinculo_movimiento"),
    }
    assert _conteo(db, case).dependientes == 4
    # The normal recompute runs after the removal, on the cleaned case.
    assert seen_at_recompute == [["1", "2", "3", "4"]]
    assert db.get(Case, case.id).last_movement_at == datetime(2026, 1, 8)


@pytest.mark.asyncio
async def test_s5_5_a_movement_with_a_hito_is_kept(db, seeded):
    lawyer, case = seeded
    stored = _store(db, case, OWN_LITS + [FOREIGN_LIT], OWN_MOVS + [FOREIGN_MOV])
    foreign = stored["movs"][-1]
    tipo = HitoTipo(code="x", label="x", nivel="junior", valor_bruto=1)
    db.add(tipo)
    db.flush()
    db.add(Hito(lawyer_id=lawyer.id, hito_tipo_id=tipo.id, valor_bruto=1, fecha_hito=date(2026, 1, 28), movement_id=foreign.id))
    db.commit()
    _switch(db, "on")

    await _consulta(db, lawyer, case, _detail(OWN_LITS, OWN_MOVS))

    after = _state(db, case)
    assert after["movs"] == _keys(OWN_MOVS + [FOREIGN_MOV])
    assert after["lits"] == _names(OWN_LITS)
    conteo = _conteo(db, case)
    assert (conteo.litigantes, conteo.movimientos, conteo.movimientos_retenidos) == (1, 0, 1)


# ---------------------------------------------------------------------------
# Only a verified, complete detail may remove anything
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "detail",
    [
        _detail([], OWN_MOVS),  # litigantes table missing
        _detail(OWN_LITS, []),  # movements table missing
        _detail([], []),  # empty
        _detail(OWN_LITS, OWN_MOVS, tribunal=OTHER_COURT),  # another tribunal
        _detail(OWN_LITS, OWN_MOVS, tribunal=""),  # tribunal unknown
        _detail(OWN_LITS, OWN_MOVS, rol="C-10222-2026"),  # another ROL
    ],
    ids=["no_litigantes", "no_movements", "empty", "other_tribunal", "no_tribunal", "other_rol"],
)
async def test_incomplete_or_unverified_detail_never_deletes(db, seeded, detail):
    lawyer, case = seeded
    _store(db, case, OWN_LITS + [FOREIGN_LIT], OWN_MOVS + [FOREIGN_MOV])
    _switch(db, "on")

    await _mis_causas(db, lawyer, detail)

    after = _state(db, case)
    assert set(_names(OWN_LITS + [FOREIGN_LIT])) <= set(after["lits"])
    assert set(_keys(OWN_MOVS + [FOREIGN_MOV])) <= set(after["movs"])
    assert _backups(db, case) == []
    assert _conteo(db, case) is None


@pytest.mark.asyncio
async def test_multi_cuaderno_detail_keeps_absent_movements_but_reconciles_litigantes(db, seeded):
    lawyer, case = seeded
    _store(db, case, OWN_LITS + [FOREIGN_LIT], OWN_MOVS + [FOREIGN_MOV])
    _switch(db, "on")
    cuadernos = [{"name": "Principal", "token": "a"}, {"name": "Apremio", "token": "b"}]

    await _consulta(db, lawyer, case, _detail(OWN_LITS, OWN_MOVS, cuadernos=cuadernos))

    after = _state(db, case)
    assert after == {"lits": _names(OWN_LITS), "movs": _keys(OWN_MOVS + [FOREIGN_MOV])}
    conteo = _conteo(db, case)
    assert (conteo.litigantes, conteo.movimientos, conteo.movimientos_sin_verificar) == (1, 0, 1)


# ---------------------------------------------------------------------------
# PRESERVE — a normal sync whose detail equals the stored state changes nothing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["consulta", "mis_causas"])
async def test_preserve_detail_equal_to_stored_state_changes_nothing(db, seeded, path):
    lawyer, case = seeded
    stored = _store(db, case, OWN_LITS, OWN_MOVS)
    db.add(Alert(lawyer_id=lawyer.id, case_id=case.id, movement_id=stored["movs"][0].id, type="new_movement", title="t"))
    db.commit()
    _switch(db, "on")
    before = _state(db, case)
    alerts_before = db.query(Alert).count()

    detail = _detail(OWN_LITS, OWN_MOVS)
    if path == "consulta":
        await _consulta(db, lawyer, case, detail)
    else:
        await _mis_causas(db, lawyer, detail)

    assert _state(db, case) == before
    assert db.query(Alert).count() == alerts_before
    assert _backups(db, case) == []
    assert _conteo(db, case) is None
    assert db.get(Case, case.id).last_movement_at == datetime(2026, 1, 8)
