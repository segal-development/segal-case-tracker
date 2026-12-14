"""S3 (odd/tasks/consulta-por-tribunal.md): the extension ingest never writes into an
arbitrary case when the firm has the same ROL in several courts.

The court comes from the payload (the detail HTML's ``Tribunal:``); when it cannot
decide between same-ROL cases of different courts the item is refused and logged.
"""

import base64
from datetime import datetime
from unittest.mock import MagicMock

import pytest

from app.models.case import Case
from app.models.case_litigante import CaseLitigante
from app.models.court import Court
from app.models.document import Document
from app.models.lawyer import Lawyer
from app.models.movement import Movement
from app.services.ingest_service import IngestService

FIRM_RUT = "16021492-9"
SYNCING_RUT = "11111111-1"
ROL = "C-10221-2026"
T15 = "15º Juzgado Civil de Santiago"
T17 = "17º Juzgado Civil de Santiago"


@pytest.fixture
def two_courts(db):
    firm = db.query(Lawyer).filter(Lawyer.rut == FIRM_RUT).first()
    if firm is None:
        firm = Lawyer(rut=FIRM_RUT, name="Firm Lawyer", is_active=True)
        db.add(firm)
    db.add(Lawyer(rut=SYNCING_RUT, name="Syncing Lawyer", is_active=True))
    c17 = Court(code="C17", name=T17, region="RM", type="civil")
    c15 = Court(code="C15", name=T15, region="RM", type="civil")
    db.add_all([c17, c15])
    db.flush()

    def case(court, rol):
        row = Case(lawyer_id=firm.id, court_id=court.id, rol=rol, competencia="civil", status="active")
        db.add(row)
        return row

    # 17º first: the lowest id, i.e. what ``.first()`` used to return.
    cases = {"17": case(c17, ROL), "15": case(c15, ROL),
             "old17": case(c17, "C-500-2019"), "old15": case(c15, "C-500-2019")}
    db.commit()
    return cases


def _detail_html(tribunal_line: str) -> str:
    return f"""
    <html><body>
      <table>
        <tr><td><strong>ROL:</strong> {ROL}</td></tr>
        {tribunal_line}
      </table>
      <div id="historiaCiv"><div class="panel panel-default"><div class="table-responsive">
        <table class="table table-bordered table-striped table-hover">
          <thead><tr><th>Folio</th><th>Doc.</th><th>Anexo</th><th>Etapa</th>
          <th>Tramite</th><th>Desc.</th><th>Fecha</th><th>Foja</th><th>Geo</th></tr></thead>
          <tbody><tr><td>1</td><td align="left"></td><td align="center"></td><td>Inicio</td>
          <td>Resolucion</td><td></td><td>Provee demanda</td><td>05/12/2026</td><td>1</td><td></td></tr></tbody>
        </table>
      </div></div></div>
      <div class="tab-pane fade" id="litigantesCiv"><div class="panel panel-default"><div class="table-responsive">
        <table class="table table-bordered table-striped table-hover">
          <thead><tr><th>Participante</th><th>Rut</th><th>Persona</th><th>Nombre o Razon Social</th></tr></thead>
          <tbody><tr><td>DTE.</td><td>76543210-K</td><td>JURIDICA</td><td>CAR S.A.</td></tr>
          <tr><td>DDO.</td><td>11234567-K</td><td>NATURAL</td><td>LARA</td></tr></tbody>
        </table>
      </div></div></div>
    </body></html>
    """


def test_movements_without_court_in_payload_are_refused_and_write_nothing(db, two_courts, caplog):
    with caplog.at_level("WARNING", logger="app.services.ingest_service"):
        result = IngestService(db).ingest_movements(
            lawyer_rut=SYNCING_RUT, competencia="civil",
            cases=[{"rol": ROL, "html": _detail_html("")}],
        )

    assert result["cases_processed"] == 0
    assert result["movements_new"] == 0 and result["litigantes_new"] == 0
    assert len(result["errors"]) == 1 and ROL in result["errors"][0]
    assert db.query(CaseLitigante).count() == 0
    assert db.query(Movement).count() == 0
    for case in two_courts.values():
        db.refresh(case)
        assert case.last_detail_checked_at is None
    assert any(ROL in r.getMessage() for r in caplog.records)


def test_movements_with_court_in_payload_pick_that_court_case(db, two_courts):
    html = _detail_html(f"<tr><td><strong>Tribunal:</strong> {T15}   </td></tr>")

    result = IngestService(db).ingest_movements(
        lawyer_rut=SYNCING_RUT, competencia="civil", cases=[{"rol": ROL, "html": html}],
    )

    assert result["cases_processed"] == 1 and result["errors"] == []
    in15, in17 = two_courts["15"], two_courts["17"]
    assert {r.case_id for r in db.query(CaseLitigante).all()} == {in15.id}
    assert {m.case_id for m in db.query(Movement).all()} == {in15.id}
    db.refresh(in17)
    assert in17.last_detail_checked_at is None


def test_documents_of_a_rol_in_several_courts_are_refused(db, two_courts):
    storage = MagicMock()

    result = IngestService(db).ingest_documents(
        lawyer_rut=SYNCING_RUT, competencia="civil", storage_service=storage,
        documents=[{"rol": ROL, "token_hash": "a" * 64, "doc_type": "resolution", "scope_key": "1",
                    "filename": "r.pdf", "content_type": "application/pdf",
                    "base64": base64.b64encode(b"%PDF-1.4 x").decode()}],
    )

    assert (result["documents_stored"], result["documents_created"], result["skipped"]) == (0, 0, 1)
    assert len(result["errors"]) == 1 and ROL in result["errors"][0]
    assert db.query(Document).count() == 0
    storage.upload.assert_not_called()


def test_failed_rol_in_several_courts_is_not_stamped(db, two_courts):
    result = IngestService(db).ingest_movements(
        lawyer_rut=SYNCING_RUT, competencia="civil", cases=[], failed_rols=["C-500-2019"],
    )

    assert result["failed_stamped"] == 0
    for key in ("old15", "old17"):
        db.refresh(two_courts[key])
        assert two_courts[key].last_detail_checked_at is None


def test_failed_rol_in_a_single_court_is_still_stamped(db, two_courts):
    db.delete(two_courts["old17"])
    db.commit()

    result = IngestService(db).ingest_movements(
        lawyer_rut=SYNCING_RUT, competencia="civil", cases=[], failed_rols=["C-500-2019"],
    )

    assert result["failed_stamped"] == 1
    db.refresh(two_courts["old15"])
    assert isinstance(two_courts["old15"].last_detail_checked_at, datetime)


@pytest.fixture
def only_in_15(db):
    """The firm has the ROL in ONE court (15º) only."""
    firm = db.query(Lawyer).filter(Lawyer.rut == FIRM_RUT).first()
    if firm is None:
        firm = Lawyer(rut=FIRM_RUT, name="Firm Lawyer", is_active=True)
        db.add(firm)
    db.add(Lawyer(rut=SYNCING_RUT, name="Syncing Lawyer", is_active=True))
    c15 = Court(code="C15", name=T15, region="RM", type="civil")
    db.add(c15)
    db.flush()
    case = Case(lawyer_id=firm.id, court_id=c15.id, rol=ROL, competencia="civil", status="active")
    db.add(case)
    db.commit()
    return case


def test_single_court_case_of_another_tribunal_than_the_payload_is_refused(db, only_in_15, caplog):
    # Verifier probe: a 17º detail used to land in the only (15º) case.
    html = _detail_html(f"<tr><td><strong>Tribunal:</strong> {T17}</td></tr>")

    with caplog.at_level("WARNING", logger="app.services.ingest_service"):
        result = IngestService(db).ingest_movements(
            lawyer_rut=SYNCING_RUT, competencia="civil", cases=[{"rol": ROL, "html": html}],
        )

    assert result["cases_processed"] == 0
    assert result["movements_new"] == 0 and result["litigantes_new"] == 0
    assert len(result["errors"]) == 1 and ROL in result["errors"][0]
    assert db.query(Movement).count() == 0
    assert db.query(CaseLitigante).count() == 0
    db.refresh(only_in_15)
    assert only_in_15.last_detail_checked_at is None
    assert any(ROL in r.getMessage() and r.levelname == "WARNING" for r in caplog.records)


def test_single_court_case_without_court_in_payload_is_still_picked(db, only_in_15):
    result = IngestService(db).ingest_movements(
        lawyer_rut=SYNCING_RUT, competencia="civil", cases=[{"rol": ROL, "html": _detail_html("")}],
    )

    assert result["cases_processed"] == 1 and result["errors"] == []
    assert {m.case_id for m in db.query(Movement).all()} == {only_in_15.id}
