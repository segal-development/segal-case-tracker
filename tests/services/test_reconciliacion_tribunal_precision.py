"""S6 — dry-run precision of the reconciliation by tribunal (verifier advisories on PR #520).

Plus the earlier verifier probes, pinned as regression tests: only "on" deletes, the brake uses the
case's prior state (and 3 of 5 brakes), a failure rolls back both the backup and the delete, the
backup holds the full row, and a single-cuaderno detail reconciles its movements.
"""

from datetime import date, datetime

import pytest
from sqlalchemy import inspect as sa_inspect

from app.models.case_deadline import CaseDeadline
from app.models.case_litigante import CaseLitigante
from app.models.movement import Movement
from app.scrapper.pjud.base import PJUDLitigante
from app.services import app_settings, reconciliacion_tribunal
from tests.services.test_reconciliacion_tribunal import (  # reuse the S5 file's helpers
    FOREIGN_LIT,
    FOREIGN_MOV,
    OWN_LITS,
    OWN_MOVS,
    SWITCH,
    _backups,
    _consulta,
    _conteo,
    _detail,
    _keys,
    _mov,
    _names,
    _state,
    _store,
    _switch,
    seed_case,
)

COUNTER_FIELDS = (
    "litigantes", "movimientos", "dependientes", "movimientos_retenidos",
    "movimientos_sin_verificar", "movimientos_deriva",
)


@pytest.fixture
def seeded(db, monkeypatch):
    return seed_case(db, monkeypatch)


def _drift(mov, text: str):
    """Same folio and date as ``mov``, different text (parser drift)."""
    return _mov(int(mov.folio), int(mov.fecha[:2]), text)


def _counters(conteo) -> dict:
    return {f: getattr(conteo, f) for f in COUNTER_FIELDS}


# ---------------------------------------------------------------------------
# S6.1 — foreign only when no movement shares folio and date
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s6_1_whitespace_drift_twin_is_kept_and_counted_as_deriva(db, seeded):
    lawyer, case = seeded
    drifted = _drift(OWN_MOVS[3], OWN_MOVS[3].descripcion + "  ")
    stored = _store(db, case, OWN_LITS, OWN_MOVS[:3] + [drifted])
    twin_id = stored["movs"][-1].id
    _switch(db, "on")

    await _consulta(db, lawyer, case, _detail(OWN_LITS, OWN_MOVS))

    db.expire_all()
    assert db.get(Movement, twin_id) is not None  # not foreign: kept
    assert _backups(db, case) == []
    conteo = _conteo(db, case)
    assert (conteo.movimientos, conteo.movimientos_deriva, conteo.frenado) == (0, 1, False)
    assert reconciliacion_tribunal.resumen(db)["total"]["movimientos_deriva"] == 1


@pytest.mark.asyncio
async def test_s6_1_brake_counts_only_foreign_movements(db, seeded):
    lawyer, case = seeded
    twins = [_drift(m, m.descripcion + " (texto distinto)") for m in OWN_MOVS[1:]]
    stored = _store(db, case, OWN_LITS, OWN_MOVS[:1] + twins + [FOREIGN_MOV])
    foreign_id = stored["movs"][-1].id
    _switch(db, "on")

    # 4 of 5 stored rows lack an exact match, but only 1 is foreign: below the brake.
    await _consulta(db, lawyer, case, _detail(OWN_LITS, OWN_MOVS))

    conteo = _conteo(db, case)
    assert (conteo.frenado, conteo.movimientos, conteo.movimientos_deriva) == (False, 1, 3)
    assert [(b.tabla, b.fila_id) for b in _backups(db, case)] == [("movements", foreign_id)]
    assert set(_keys(twins)) <= set(_state(db, case)["movs"])


@pytest.mark.asyncio
async def test_s6_1_same_folio_other_date_is_still_foreign(db, seeded):
    lawyer, case = seeded
    other_date = _mov(4, 20, OWN_MOVS[3].descripcion + " ")  # folio 4, but 20/01 instead of 08/01
    _store(db, case, OWN_LITS, OWN_MOVS[:3] + [other_date])

    await _consulta(db, lawyer, case, _detail(OWN_LITS, OWN_MOVS))

    conteo = _conteo(db, case)
    assert (conteo.modo, conteo.movimientos, conteo.movimientos_deriva) == ("dry_run", 1, 0)


# ---------------------------------------------------------------------------
# S6.2 — the dry run records which rows would be removed
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s6_2_dry_run_records_the_rows_that_would_be_removed(db, seeded):
    lawyer, case = seeded
    stored = _store(db, case, OWN_LITS + [FOREIGN_LIT], OWN_MOVS + [FOREIGN_MOV])
    lit, mov = stored["lits"][-1], stored["movs"][-1]

    await _consulta(db, lawyer, case, _detail(OWN_LITS, OWN_MOVS))

    assert _conteo(db, case).filas == {
        "movimientos": [{"id": mov.id, "folio": "9", "fecha": "2026-01-28"}],
        "litigantes": [{"id": lit.id, "participante": "DDO."}],
        "truncado": False,
    }
    muestra = reconciliacion_tribunal.resumen(db)["muestra"]
    assert muestra == [{
        "case_id": case.id, "modo": "dry_run", "frenado": False,
        "movimientos": [{"id": mov.id, "folio": "9", "fecha": "2026-01-28"}],
        "litigantes": [{"id": lit.id, "participante": "DDO."}],
        "truncado": False,
    }]


@pytest.mark.asyncio
async def test_s6_2_row_list_is_bounded_and_flags_truncation(db, seeded):
    lawyer, case = seeded
    foreign_lits = [
        PJUDLitigante("DDO.", f"{20000000 + i}-{i % 10}", "NATURAL", f"AJENO {i}") for i in range(55)
    ]
    _store(db, case, OWN_LITS + foreign_lits, OWN_MOVS + [FOREIGN_MOV])

    await _consulta(db, lawyer, case, _detail(OWN_LITS, OWN_MOVS))

    conteo = _conteo(db, case)
    assert (conteo.litigantes, conteo.movimientos) == (55, 1)
    filas = conteo.filas
    assert (len(filas["movimientos"]), len(filas["litigantes"]), filas["truncado"]) == (1, 49, True)


# ---------------------------------------------------------------------------
# S6.3 — a later clean verified fetch clears the counter
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s6_3_later_clean_verified_fetch_clears_the_counter(db, seeded):
    lawyer, case = seeded
    _store(db, case, OWN_LITS + [FOREIGN_LIT], OWN_MOVS + [FOREIGN_MOV])
    await _consulta(db, lawyer, case, _detail(OWN_LITS, OWN_MOVS))
    assert _counters(_conteo(db, case))["movimientos"] == 1

    # The case is now clean against a verified detail (it carries every stored row).
    await _consulta(db, lawyer, case, _detail(OWN_LITS + [FOREIGN_LIT], OWN_MOVS + [FOREIGN_MOV]))

    db.expire_all()
    conteo = _conteo(db, case)
    assert _counters(conteo) == dict.fromkeys(COUNTER_FIELDS, 0)
    assert (conteo.frenado, conteo.motivo_freno, conteo.filas) == (False, None, None)
    resumen = reconciliacion_tribunal.resumen(db)
    assert resumen["total"]["dry_run"]["casos"] == 0
    assert resumen["muestra"] == []


@pytest.mark.asyncio
async def test_s6_3_a_braked_case_is_cleared_by_a_later_clean_fetch(db, seeded):
    lawyer, case = seeded
    _store(db, case, OWN_LITS, OWN_MOVS)
    await _consulta(db, lawyer, case, _detail(OWN_LITS, OWN_MOVS[:1]))  # 3 of 4 absent: braked
    assert _conteo(db, case).frenado is True

    await _consulta(db, lawyer, case, _detail(OWN_LITS, OWN_MOVS))

    db.expire_all()
    assert (_conteo(db, case).frenado, _conteo(db, case).movimientos) == (False, 0)
    assert reconciliacion_tribunal.resumen(db)["casos_frenados"] == []


@pytest.mark.asyncio
async def test_s6_3_clean_but_unverified_fetch_leaves_the_counter(db, seeded):
    from tests.services.test_reconciliacion_tribunal import OTHER_COURT, _mis_causas

    lawyer, case = seeded
    _store(db, case, OWN_LITS + [FOREIGN_LIT], OWN_MOVS + [FOREIGN_MOV])
    await _consulta(db, lawyer, case, _detail(OWN_LITS, OWN_MOVS))

    full = [OWN_LITS + [FOREIGN_LIT], OWN_MOVS + [FOREIGN_MOV]]
    await _mis_causas(db, lawyer, _detail(*full, tribunal=OTHER_COURT))

    db.expire_all()
    assert (_conteo(db, case).litigantes, _conteo(db, case).movimientos) == (1, 1)


# ---------------------------------------------------------------------------
# S6.4 — a manual plazo's lost link is backed up
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s6_4_unlinked_plazos_back_up_their_previous_links(db, seeded):
    lawyer, case = seeded
    stored = _store(db, case, OWN_LITS, OWN_MOVS + [FOREIGN_MOV])
    foreign = stored["movs"][-1]
    manual = CaseDeadline(
        case_id=case.id, deadline_type="manual_x", due_date=date(2026, 2, 9),
        triggered_at=date(2026, 1, 28), status="active", source_movement_id=foreign.id, is_manual=True,
    )
    verdict = CaseDeadline(
        case_id=case.id, deadline_type="manual_y", due_date=date(2026, 1, 20), triggered_at=date(2026, 1, 6),
        status="superseded", verdict="cumplido", verdict_movement_id=foreign.id, is_manual=True,
    )
    db.add_all([manual, verdict])
    db.commit()
    manual_id, verdict_id, foreign_id = manual.id, verdict.id, foreign.id
    _switch(db, "on")

    await _consulta(db, lawyer, case, _detail(OWN_LITS, OWN_MOVS))

    db.expire_all()
    assert db.get(CaseDeadline, manual_id).source_movement_id is None
    assert db.get(CaseDeadline, verdict_id).verdict_movement_id is None
    links = {
        b.fila_id: b for b in _backups(db, case)
        if b.tabla == "case_deadlines" and b.motivo == "vinculo_movimiento"
    }
    assert set(links) == {manual_id, verdict_id}
    assert links[manual_id].datos["source_movement_id"] == foreign_id
    assert links[manual_id].datos["deadline_type"] == "manual_x"
    assert links[verdict_id].datos["verdict_movement_id"] == foreign_id
    assert _conteo(db, case).dependientes == 0  # an unlinked plazo is not removed


# ---------------------------------------------------------------------------
# Regression probes (verifier, PR #520)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["ON", " on", "on ", "true", "1", "", "dry_run"])
def test_probe_only_exact_on_deletes(db, value):
    app_settings.set_text(db, SWITCH, value)
    db.commit()
    assert reconciliacion_tribunal.modo(db) == "dry_run"
    app_settings.set_text(db, SWITCH, "on")
    db.commit()
    assert reconciliacion_tribunal.modo(db) == "on"


@pytest.mark.asyncio
async def test_probe_brake_uses_the_prior_state(db, seeded):
    lawyer, case = seeded
    second_foreign = _mov(10, 27, "Otra resolución ajena")
    _store(db, case, OWN_LITS, OWN_MOVS[:1] + [FOREIGN_MOV, second_foreign])
    _switch(db, "on")
    before = _state(db, case)

    # The fetch brings 3 new movements: 2 of 6 after it, but 2 of the 3 the case had before.
    await _consulta(db, lawyer, case, _detail(OWN_LITS, OWN_MOVS))

    assert set(before["movs"]) <= set(_state(db, case)["movs"])
    assert _backups(db, case) == []
    conteo = _conteo(db, case)
    assert (conteo.frenado, conteo.motivo_freno, conteo.movimientos) == (True, "movimientos", 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("own, braked", [(2, True), (3, False)], ids=["3_of_5", "2_of_5"])
async def test_probe_brake_at_3_of_5(db, seeded, own, braked):
    lawyer, case = seeded
    foreign = [_mov(20 + i, 20 + i, f"Ajeno {i}") for i in range(5 - own)]
    _store(db, case, OWN_LITS, OWN_MOVS[:own] + foreign)
    _switch(db, "on")

    await _consulta(db, lawyer, case, _detail(OWN_LITS, OWN_MOVS[:own]))

    conteo = _conteo(db, case)
    assert (conteo.frenado, conteo.movimientos) == (braked, 5 - own)
    assert len(_backups(db, case)) == (0 if braked else 5 - own)
    assert len(conteo.filas["movimientos"]) == 5 - own


@pytest.mark.asyncio
async def test_probe_failure_rolls_back_both_backup_and_delete(db, seeded, monkeypatch):
    lawyer, case = seeded
    _store(db, case, OWN_LITS + [FOREIGN_LIT], OWN_MOVS + [FOREIGN_MOV])
    _switch(db, "on")
    before = _state(db, case)

    def _boom(*a, **kw):
        raise RuntimeError("counter write failed")

    monkeypatch.setattr(reconciliacion_tribunal, "_guardar_conteo", _boom)

    await _consulta(db, lawyer, case, _detail(OWN_LITS, OWN_MOVS))  # the sync still succeeds

    assert _state(db, case) == before
    assert _backups(db, case) == []
    assert _conteo(db, case) is None


@pytest.mark.asyncio
async def test_probe_backup_holds_the_full_row(db, seeded):
    lawyer, case = seeded
    stored = _store(db, case, OWN_LITS + [FOREIGN_LIT], OWN_MOVS + [FOREIGN_MOV])
    rows = {"case_litigantes": stored["lits"][-1], "movements": stored["movs"][-1]}
    expected = {}
    for tabla, row in rows.items():
        cols = {a.key: getattr(row, a.key) for a in sa_inspect(row).mapper.column_attrs}
        expected[tabla] = {
            k: v.isoformat() if isinstance(v, (datetime, date)) else v for k, v in cols.items()
        }
    _switch(db, "on")

    await _consulta(db, lawyer, case, _detail(OWN_LITS, OWN_MOVS))

    assert {b.tabla: b.datos for b in _backups(db, case)} == expected
    assert db.query(CaseLitigante).filter_by(id=rows["case_litigantes"].id).count() == 0


@pytest.mark.asyncio
async def test_probe_single_cuaderno_detail_reconciles_movements(db, seeded):
    lawyer, case = seeded
    _store(db, case, OWN_LITS + [FOREIGN_LIT], OWN_MOVS + [FOREIGN_MOV])
    _switch(db, "on")

    await _consulta(db, lawyer, case, _detail(OWN_LITS, OWN_MOVS, cuadernos=[{"name": "Principal", "token": "a"}]))

    assert _state(db, case) == {"lits": _names(OWN_LITS), "movs": _keys(OWN_MOVS)}
    conteo = _conteo(db, case)
    assert (conteo.movimientos, conteo.movimientos_sin_verificar) == (1, 0)
