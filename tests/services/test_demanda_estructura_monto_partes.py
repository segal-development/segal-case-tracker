"""S24.3 monto parser and S24.1 Excel party columns (pure helpers)."""
import pytest

from app.services import demanda_estructura as de


@pytest.mark.parametrize(
    "texto,esperado",
    [
        ("Demanda ejecutiva por la suma de $ 1.234.567, más intereses.", 1234567),
        ("cobro de la suma de $1.234.567.- por concepto de pagaré", 1234567),
        ("por la suma de $ 12.345.678 (doce millones)", 12345678),
        ("por la suma de 2.500.000 pesos, más reajustes", 2500000),
        ("por la suma de $ 2.500.000 pesos.", 2500000),
        ("POR LA SUMA DE $ 900.000", 900000),
        ("la suma\nde $\n1.500.000", 1500000),
        ("por la suma de $ 450000", 450000),
        ("por la cantidad de $ 3.000.000", 3000000),
        ("por la suma total de $ 3.000.000", 3000000),
        ("por la suma de $ 1.000.000 y luego la suma de $ 5.000.000", 1000000),  # first = main amount
    ],
)
def test_extraer_monto_variantes(texto, esperado):
    assert de.extraer_monto(texto) == esperado


@pytest.mark.parametrize(
    "texto",
    [None, "", "   ", "Sin monto alguno en este texto", "por la suma de $ cero", "por la suma de $ 0",
     "monto indeterminado $ 1.000", "por la suma de $ 1.234,50", "la suma de 1.500.000", "la suma de 12.34 pesos"],
)
def test_extraer_monto_never_guesses(texto):
    assert de.extraer_monto(texto) is None


LIT = [
    {"participante": "DTE.", "persona": "JURIDICA", "nombre": "BANCO EJEMPLO S.A."},
    {"participante": "AB.DTE", "persona": "NATURAL", "nombre": "ABOGADA FICTICIA (Poder Amplio)"},
    {"participante": "DDO.", "persona": "NATURAL", "nombre": "FICTICIO UNO"},
    {"participante": "DDO.", "persona": "NATURAL", "nombre": "FICTICIO DOS"},
]
RUTS = [
    {"rol": "DTE.", "nombre": "BANCO EJEMPLO S.A.", "rut": "11.111.111-1"},
    {"rol": "AB.DTE", "nombre": "ABOGADA FICTICIA (Poder Amplio)", "rut": "4-4"},
    {"rol": "DDO.", "nombre": "FICTICIO UNO", "rut": "2-7"},
    {"rol": "DDO.", "nombre": "FICTICIO DOS", "rut": "3-5"},
]


def test_excel_partes_join_with_slash_in_same_order_and_ruts_when_enabled():
    out = de.partes_para_excel(LIT, RUTS, con_rut=True)
    assert out == {
        "rut_demandado": "2-7 / 3-5",
        "nombre_demandado": "FICTICIO UNO / FICTICIO DOS",
        "rut_demandante": "11.111.111-1",
        "nombre_demandante": "BANCO EJEMPLO S.A.",
    }


def test_excel_partes_ruts_empty_when_switch_off_names_kept():
    out = de.partes_para_excel(LIT, RUTS, con_rut=False)
    assert out["rut_demandado"] == "" and out["rut_demandante"] == ""
    assert out["nombre_demandado"] == "FICTICIO UNO / FICTICIO DOS"


@pytest.mark.parametrize("ruts", [None, []])
def test_excel_partes_without_stored_ruts_leaves_rut_empty(ruts):
    out = de.partes_para_excel(LIT, ruts, con_rut=True)
    assert out["rut_demandado"] == "" and out["nombre_demandado"] == "FICTICIO UNO / FICTICIO DOS"


def test_excel_partes_without_parties_is_all_empty():
    assert de.partes_para_excel(None, None, con_rut=True) == {
        "rut_demandado": "", "nombre_demandado": "", "rut_demandante": "", "nombre_demandante": "",
    }


@pytest.mark.parametrize("texto", [
    "la suma de $ 1234.50", "la suma de $ 1234,50", "la suma de $ 15000000,00",
    "la suma de $ 12.34.567", "la suma de $ 1.2345",
])
def test_monto_ambiguo_o_con_decimales_es_none(texto):
    """Verifier blocker: a truncated prefix must never be returned as the amount."""
    assert de.extraer_monto(texto) is None
