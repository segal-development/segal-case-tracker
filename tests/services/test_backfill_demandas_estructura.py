"""scripts/backfill_demandas_estructura.py against the test DB."""
from datetime import date
from pathlib import Path

import pytest

from app.models.demanda_publica import DemandaPublica
from scripts import backfill_demandas_estructura as bf

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "pjud_publico"


def _txt(name):
    return (FIX / name).read_text(encoding="utf-8")


def _dem(db, rol, texto, **kw):
    d = DemandaPublica(rol=rol, tribunal="T", caratulado="A / B", fecha_ingreso=date(2026, 11, 1), litigantes=[], texto_demanda=texto, **kw)
    db.add(d)
    db.commit()
    return d


def _seed(db):
    _dem(db, "C-1-2026", _txt("demanda_texto_completo.txt"))
    _dem(db, "C-2-2026", _txt("demanda_texto_solo_principal.txt"))
    _dem(db, "C-3-2026", _txt("demanda_texto_sin_resumen.txt"))
    _dem(db, "C-4-2026", None)


def test_dry_run_counts_and_writes_nothing(db, capsys):
    _seed(db)
    counts = bf.run(db, apply=False)
    assert counts["scanned"] == 4 and counts["changed"] == 3
    assert (counts["materia"], counts["procedimiento"], counts["documento_codigo"], counts["petitorio"], counts["texto"]) == (1, 1, 1, 2, 3)
    db.expire_all()
    d = db.query(DemandaPublica).filter_by(rol="C-1-2026").one()
    assert d.materia is None and not d.petitorio and "Recuerda" in d.texto_demanda


def test_apply_fills_and_cleans_without_inventing_procedimiento(db):
    _seed(db)
    bf.run(db, apply=True)
    db.expire_all()
    a = db.query(DemandaPublica).filter_by(rol="C-1-2026").one()
    assert a.materia == "Cobro de pagaré" and a.documento_codigo == "DOC-2026-0001"
    assert a.procedimiento is None and len(a.petitorio) == 5 and "Recuerda" not in a.texto_demanda
    b = db.query(DemandaPublica).filter_by(rol="C-2-2026").one()
    assert b.procedimiento == "Ordinario"
    c = db.query(DemandaPublica).filter_by(rol="C-3-2026").one()
    assert c.petitorio in (None, []) and c.materia is None


def test_apply_keeps_existing_values_and_is_idempotent(db):
    _dem(db, "C-1-2026", _txt("demanda_texto_completo.txt"), materia="Manual", procedimiento="Sumario")
    bf.run(db, apply=True)
    db.expire_all()
    d = db.query(DemandaPublica).one()
    assert d.materia == "Manual" and d.procedimiento == "Sumario"
    again = bf.run(db, apply=False)
    assert again["changed"] == 0


def test_main_requires_a_mode_and_dry_run_prints_counts(db, capsys, monkeypatch):
    with pytest.raises(SystemExit):
        bf.main([])
    _seed(db)
    monkeypatch.setattr(bf, "_open_session", lambda: db)
    assert bf.main(["--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "dry-run" in out and "changed: 3" in out
    db.expire_all()
    assert db.query(DemandaPublica).filter_by(rol="C-1-2026").one().materia is None
