"""parse_modal reads Proc. and (when present) Materia."""
from pathlib import Path

from app.scrapper.pjud import publico_fecha as pf

FIX = Path(__file__).resolve().parents[2] / "fixtures" / "pjud_publico"


def _read(name):
    return (FIX / name).read_text(encoding="utf-8")


def test_procedimiento_from_proc_not_estado_proc():
    m = pf.parse_modal(_read("modal_sin_abogado.html"))
    assert m.procedimiento == "Ejecutivo Obligación de Dar"
    assert m.materia is None
    assert m.rol == "C-1002-2026" and m.tribunal == "1º Juzgado Civil de Santiago"


def test_materia_when_present():
    m = pf.parse_modal(_read("modal_con_materia.html"))
    assert (m.procedimiento, m.materia) == ("Ordinario", "Cobro de pesos")


def test_empty_html_gives_none():
    m = pf.parse_modal("")
    assert m.procedimiento is None and m.materia is None
