"""Pure helpers of the structured demand viewer (synthetic fixtures, invented names)."""
from pathlib import Path

import pytest

from app.services import demanda_estructura as de

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "pjud_publico"


def _read(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8")


def _lit(code, nombre, persona="Jurídica"):
    return {"participante": code, "persona": persona, "nombre": nombre}


def test_partes_groups_by_code():
    partes = de.partes_desde_litigantes(
        [
            _lit("DTE.", "BANCO EJEMPLO S.A."),
            _lit("AB.DTE", "FICTICIA UNO", "Natural"),
            _lit("AP.DTE", "FICTICIA DOS", "Natural"),
            _lit("DDO.", "FICTICIO TRES", "Natural"),
        ]
    )
    assert partes == {
        "demandantes": [{"nombre": "BANCO EJEMPLO S.A.", "persona": "Jurídica"}],
        "representantes": [
            {"tipo": "AB", "nombre": "FICTICIA UNO"},
            {"tipo": "AP", "nombre": "FICTICIA DOS"},
        ],
        "demandados": [{"nombre": "FICTICIO TRES", "persona": "Natural"}],
    }


def test_partes_codes_stripped_and_case_insensitive_and_unknown_ignored():
    partes = de.partes_desde_litigantes(
        [_lit(" dte. ", "A"), _lit("ab.dte", "B"), _lit(" ddo.", "C"), _lit("DDOR.", "X"), _lit("TER.", "Y")]
    )
    assert [x["nombre"] for x in partes["demandantes"]] == ["A"]
    assert partes["representantes"] == [{"tipo": "AB", "nombre": "B"}]
    assert [x["nombre"] for x in partes["demandados"]] == ["C"]


def test_partes_drops_suffixes_and_never_exposes_rut():
    partes = de.partes_desde_litigantes(
        [
            {"participante": "AP.DTE", "rut": "1-9", "persona": "Natural", "nombre": "FICTICIA DOS (Sin Acreditacion)"},
            _lit("AB.DTE", "FICTICIA UNO (Poder Amplio)", "Natural"),
            _lit("DTE.", "BANCO EJEMPLO S.A. (CHILE)"),
        ]
    )
    assert partes["representantes"] == [
        {"tipo": "AP", "nombre": "FICTICIA DOS"},
        {"tipo": "AB", "nombre": "FICTICIA UNO"},
    ]
    assert partes["demandantes"][0]["nombre"] == "BANCO EJEMPLO S.A. (CHILE)"
    assert "1-9" not in repr(partes)


@pytest.mark.parametrize("bad", [None, [], "x", [None], [{"nombre": "A"}], [3]])
def test_partes_never_raises(bad):
    assert de.partes_desde_litigantes(bad) == {"demandantes": [], "representantes": [], "demandados": []}


def test_petitorio_semicolon_separated():
    items = de.separar_petitorio(_read("demanda_texto_completo.txt"))
    assert [i["titulo"] for i in items] == [
        "EN LO PRINCIPAL", "PRIMER OTROSÍ", "SEGUNDO OTROSÍ", "TERCER OTROSÍ", "EN EL OTROSÍ",
    ]
    assert items[0]["texto"] == "Demanda ejecutiva de cobro de pagaré"
    assert items[4]["texto"] == "Forma de notificación"


def test_petitorio_newline_separated_with_accent_and_case_variants():
    items = de.separar_petitorio(_read("demanda_texto_otrosi_lineas.txt"))
    assert items == [
        {"titulo": "EN LO PRINCIPAL", "texto": "Demanda de cobro de pesos"},
        {"titulo": "PRIMER OTROSÍ", "texto": "Medida precautoria"},
        {"titulo": "SEGUNDO OTROSÍ", "texto": "Acompaña documentos"},
        {"titulo": "EN EL OTROSÍ", "texto": "Personería"},
    ]


def test_petitorio_single_item_and_not_found():
    assert de.separar_petitorio(_read("demanda_texto_solo_principal.txt")) == [
        {"titulo": "EN LO PRINCIPAL", "texto": "Demanda de cobro de pesos"}
    ]
    assert de.separar_petitorio(_read("demanda_texto_sin_resumen.txt")) == []


@pytest.mark.parametrize("bad", [None, "", "   ", 5])
def test_petitorio_never_raises(bad):
    assert de.separar_petitorio(bad) == []


def test_limpiar_removes_the_pjud_notice_and_trailing_space():
    out = de.limpiar_texto(_read("demanda_texto_completo.txt"))
    assert "Recuerda que te puedes comunicar" not in out and "Escanea el código" not in out
    assert out.endswith("tener por interpuesta la demanda.")
    assert "Que vengo en demandar" in out


def test_limpiar_trailing_whitespace_and_idempotent():
    out = de.limpiar_texto(_read("demanda_texto_otrosi_lineas.txt"))
    assert out.endswith("Segundo párrafo con  espacios.")
    assert "prueba.   \n" not in out
    assert de.limpiar_texto(out) == out
    assert de.limpiar_texto(None) is None


def test_limpiar_notice_in_the_middle_keeps_the_rest():
    txt = "Antes.\n\nRecuerda que te puedes comunicar con nosotros por X. Escanea el código QR.\n\nDespués."
    out = de.limpiar_texto(txt)
    assert "Antes." in out and "Después." in out and "Recuerda" not in out and "QR" not in out


def test_materia_and_documento_codigo():
    txt = _read("demanda_texto_completo.txt")
    assert de.extraer_materia(txt) == "Cobro de pagaré"
    assert de.extraer_documento_codigo(txt) == "DOC-2026-0001"
    sin = _read("demanda_texto_sin_resumen.txt")
    assert de.extraer_materia(sin) is None and de.extraer_documento_codigo(sin) is None
    assert de.extraer_materia(None) is None and de.extraer_documento_codigo(None) is None


def test_procedimiento_only_from_an_explicit_line():
    assert de.extraer_procedimiento(_read("demanda_texto_solo_principal.txt")) == "Ordinario"
    assert de.extraer_procedimiento(_read("demanda_texto_completo.txt")) is None


# --- Real-layout regressions (30/11: 2 of 15 prod demands kept the notice; a wrapped
# --- summary block was cut after its first line). Synthetic text, invented names.
_REAL_LAYOUT = (
    "DEMANDANTE : BANCO FICTICIO S.A.\n"
    "DEMANDADO : PERSONA INVENTADA UNO\n"
    "Recuerda que te puedes\ncomunicar con nosotros.\nEscanea el código y te\npodremos atender.\n"
    "EN LO PRINCIPAL: Demanda ejecutiva y mandamiento de ejecución y embargo; PRIMER OTROSÍ: Téngase presente\n"
    "determinación del monto capital; SEGUNDO OTROSÍ: Se tenga presente; TERCER OTROSÍ: Acompaña documentos bajo el\n"
    "apercibimiento que indica; CUARTO OTROSÍ: Acredita Personería; QUINTO OTROSÍ: Solicita exhorto;\n"
    "SEXTO OTROSÍ: Se tenga Presente; ; SÉPTIMO OTROSÍ: Señala forma de notificación.\n"
    "JUZGADO CIVIL DE SANTIAGO\n"
    "ABOGADO INVENTADO, abogado, en representación de BANCO FICTICIO S.A.\n"
)


def test_notice_split_over_lines_is_removed():
    from app.services.demanda_estructura import limpiar_texto

    out = limpiar_texto(_REAL_LAYOUT)
    assert "Recuerda que te puedes" not in out
    assert "Escanea el código" not in out
    assert "podremos atender" not in out
    assert "DEMANDADO : PERSONA INVENTADA UNO" in out
    assert "EN LO PRINCIPAL" in out


def test_wrapped_summary_block_keeps_every_otrosi():
    from app.services.demanda_estructura import separar_petitorio

    items = separar_petitorio(_REAL_LAYOUT)
    assert [i["titulo"] for i in items] == [
        "EN LO PRINCIPAL", "PRIMER OTROSÍ", "SEGUNDO OTROSÍ", "TERCER OTROSÍ",
        "CUARTO OTROSÍ", "QUINTO OTROSÍ", "SEXTO OTROSÍ", "SÉPTIMO OTROSÍ",
    ]
    assert items[1]["texto"] == "Téngase presente determinación del monto capital"
    assert items[3]["texto"] == "Acompaña documentos bajo el apercibimiento que indica"
    assert items[6]["texto"] == "Se tenga Presente"
    assert items[7]["texto"] == "Señala forma de notificación"
    assert all("JUZGADO" not in i["texto"] for i in items)


# --- PJUD cuts the carátula at ~25 chars even in the detail modal (seen 30/11:
# --- "PROMOTORA CMR FALABELLA S"). The full one is rebuilt from the litigantes.
def test_caratula_completa_from_partes():
    from app.services.demanda_estructura import caratula_completa

    lit = [
        {"participante": "DTE.", "persona": "JURIDICA", "nombre": "PROMOTORA CMR FALABELLA S.A."},
        {"participante": "AB.DTE", "persona": "NATURAL", "nombre": "ABOGADO INVENTADO (Poder Amplio)"},
        {"participante": "DDO.", "persona": "NATURAL", "nombre": "PERSONA INVENTADA UNO"},
    ]
    assert caratula_completa("PROMOTORA CMR FALABELLA S", lit) == "PROMOTORA CMR FALABELLA S.A. / PERSONA INVENTADA UNO"


def test_caratula_completa_several_demandados_and_fallback():
    from app.services.demanda_estructura import caratula_completa

    lit = [
        {"participante": "DTE.", "nombre": "BANCO FICTICIO S.A."},
        {"participante": "DDO.", "nombre": "UNO"},
        {"participante": "DDO.", "nombre": "DOS"},
    ]
    assert caratula_completa("BANCO FICTICIO S.A./UNO", lit) == "BANCO FICTICIO S.A. / UNO y otro"
    assert caratula_completa("CORTADA", []) == "CORTADA"
    assert caratula_completa("CORTADA", None) == "CORTADA"
    assert caratula_completa(None, [{"participante": "DDO.", "nombre": "X"}]) == ""
