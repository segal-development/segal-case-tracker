"""S4 (odd/tasks/consulta-por-tribunal.md): _pick_db_case_for_api_case never falls back
to the lowest id when the ROL repeats across courts and none is the api case's tribunal."""

from types import SimpleNamespace

from app.models.case import Case
from app.models.court import Court
from app.models.lawyer import Lawyer
from app.services.sync_service import _pick_db_case_for_api_case

ROL = "C-10221-2026"
T15 = "15º Juzgado Civil de Santiago"
T17 = "17º Juzgado Civil de Santiago"


def _seed(db):
    lawyer = Lawyer(rut="11111111-1", name="Test Lawyer", is_active=True)
    c17 = Court(code="C17", name=T17, region="RM", type="civil")
    c15 = Court(code="C15", name=T15, region="RM", type="civil")
    db.add_all([lawyer, c17, c15])
    db.flush()
    # The 17º row has the lowest id: the old fallback would pick it.
    in17 = Case(lawyer_id=lawyer.id, court_id=c17.id, rol=ROL, competencia="civil", status="active")
    in15 = Case(lawyer_id=lawyer.id, court_id=c15.id, rol=ROL, competencia="civil", status="active")
    db.add_all([in17, in15])
    db.commit()
    return lawyer, in17, in15


def _api(tribunal):
    return SimpleNamespace(rol=ROL, tribunal=tribunal, cuaderno="Principal")


def test_several_candidates_none_of_the_api_tribunal_is_skipped_and_logged(db, caplog):
    lawyer, _, _ = _seed(db)

    with caplog.at_level("WARNING", logger="app.services.sync_service"):
        picked = _pick_db_case_for_api_case(db, lawyer.id, ROL, _api("19º Juzgado Civil de Santiago"))

    assert picked is None
    assert any(ROL in r.getMessage() and "skip" in r.getMessage() for r in caplog.records)


def test_several_candidates_and_no_api_tribunal_is_skipped(db):
    lawyer, _, _ = _seed(db)

    assert _pick_db_case_for_api_case(db, lawyer.id, ROL, _api(None)) is None


def test_matching_court_is_still_picked_over_the_lowest_id(db):
    lawyer, _, in15 = _seed(db)

    picked = _pick_db_case_for_api_case(db, lawyer.id, ROL, _api("15 JUZGADO CIVIL DE SANTIAGO"))

    assert picked is not None and picked.id == in15.id


def _seed_one(db, court_name, procedures=("Principal",)):
    lawyer = Lawyer(rut="11111111-1", name="Test Lawyer", is_active=True)
    court = Court(code="CX", name=court_name, region="RM", type="civil")
    db.add_all([lawyer, court])
    db.flush()
    cases = [Case(lawyer_id=lawyer.id, court_id=court.id, rol=ROL, competencia="civil",
                  status="active", procedure=p) for p in procedures]
    db.add_all(cases)
    db.commit()
    return lawyer, cases


def test_single_candidate_of_another_tribunal_is_skipped_and_logged(db, caplog):
    lawyer, _ = _seed_one(db, T15)

    with caplog.at_level("WARNING", logger="app.services.sync_service"):
        picked = _pick_db_case_for_api_case(db, lawyer.id, ROL, _api(T17))

    assert picked is None
    assert any(ROL in r.getMessage() and "skip" in r.getMessage() for r in caplog.records)


def test_single_candidate_without_api_tribunal_is_still_picked(db):
    lawyer, (only,) = _seed_one(db, T15)

    picked = _pick_db_case_for_api_case(db, lawyer.id, ROL, _api(""))

    assert picked is not None and picked.id == only.id


def test_two_cuadernos_of_one_court_without_api_tribunal_pick_by_cuaderno(db):
    # origin/main behaviour: same court, empty tribunal -> the cuaderno decides.
    lawyer, (_, apremio) = _seed_one(db, T15, procedures=("Principal", "Apremio"))
    api = SimpleNamespace(rol=ROL, tribunal="", cuaderno="Apremio")

    picked = _pick_db_case_for_api_case(db, lawyer.id, ROL, api)

    assert picked is not None and picked.id == apremio.id
