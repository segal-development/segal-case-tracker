"""S7.1-S7.4: rule-based ``resumen`` of a PJUD movement (no AI, no DB, no I/O).

Every sample is invented: names, RUTs and ROLs belong to nobody.
"""

import pytest

from app.services.resumen_movimiento import (
    RESUMEN_MAX_CHARS,
    SIN_TEXTO,
    resumir,
)

ESCRITO = """EN LO PRINCIPAL: Opone excepciones; PRIMER OTROSÍ: Acompaña documentos; SEGUNDO OTROSÍ: Patrocinio y poder.

S.J.L. EN LO CIVIL DE SANTIAGO (7°)

MARTINA SOTOMAYOR VALDEBENITO, abogada, cédula de identidad N° 11.111.111-1, en
representación de FERNANDO ARAYA QUINTEROS, en autos ejecutivos caratulados
"BANCO AUSTRAL / ARAYA", ROL C-4821-2025, a US. respetuosamente digo:

Que vengo en oponer las excepciones del artículo 464 del Código de Procedimiento Civil.

POR TANTO, ruego a US. tener por opuestas las excepciones.

PRIMER OTROSÍ: Sírvase US. tener por acompañados los documentos que indico.
"""

RESOLUCION_HEADER = """C-4821-2025
Foja: 1
FOJA: 15 .- .-
NOMENCLATURA : 1. [40]Providencia
JUZGADO : 7º Juzgado Civil de Santiago
CAUSA ROL : C-4821-2025
CARATULADO : BANCO AUSTRAL/ARAYA

Santiago, doce de diciembre de dos mil veinticinco
"""

RESOLUCION_FOOTER = """
Proveyó doña ROSARIO MELLADO FUENTES, Juez Titular.

En Santiago, a doce de diciembre de dos mil veinticinco, se notificó por el estado
diario la resolución precedente.
A contar del 7 de septiembre de 2025, la hora visualizada corresponde al horario de
verano establecido en Chile Continental.
"""


def _resolucion(cuerpo: str) -> str:
    return RESOLUCION_HEADER + cuerpo + RESOLUCION_FOOTER


# --- S7.1 sumilla of an escrito ------------------------------------------------


def test_escrito_sumilla_one_line_per_part():
    resumen = resumir("Escrito", "Opone excepciones", "15", "Excepciones", ESCRITO)

    assert resumen == (
        "Escrito — Opone excepciones (folio 15, etapa Excepciones)\n"
        "En lo principal: Opone excepciones;\n"
        "Primer otrosí: Acompaña documentos;\n"
        "Segundo otrosí: Patrocinio y poder"
    )


@pytest.mark.parametrize(
    "texto, partes",
    [
        (  # lowercase, OTROSI without accent
            "en lo principal: opone excepciones; primer otrosi: acompaña documentos.\n\nS.J.L.",
            ["En lo principal: opone excepciones;", "Primer otrosí: acompaña documentos"],
        ),
        (  # extra spaces, one heading per line
            "EN  LO   PRINCIPAL :  Demanda ejecutiva;\n"
            "PRIMER   OTROSI:  Señala bienes para la traba del embargo;\n"
            "SEGUNDO OTROSÍ: Patrocinio y poder.\n\nS.J.L.",
            [
                "En lo principal: Demanda ejecutiva;",
                "Primer otrosí: Señala bienes para la traba del embargo;",
                "Segundo otrosí: Patrocinio y poder",
            ],
        ),
        (  # plain OTROSÍ and ordinal words with/without accent
            "EN LO PRINCIPAL: Téngase presente; OTROSÍ: Acompaña escritura; "
            "TERCER OTROSÍ: Forma de notificación; SEPTIMO OTROSI: Exhorto.\n\nS.J.L.",
            [
                "En lo principal: Téngase presente;",
                "Otrosí: Acompaña escritura;",
                "Tercer otrosí: Forma de notificación;",
                "Séptimo otrosí: Exhorto",
            ],
        ),
    ],
)
def test_escrito_sumilla_tolerates_spelling_variants(texto, partes):
    resumen = resumir("Escrito", "Demanda", None, None, texto)

    assert resumen.split("\n") == ["Escrito — Demanda", *partes]


# --- S7.2 operative part of a resolución ---------------------------------------


@pytest.mark.parametrize(
    "cuerpo, operativa",
    [
        (
            "Téngase presente el patrocinio y poder conferido a la abogada.\n",
            "Téngase presente el patrocinio y poder conferido a la abogada.",
        ),
        (
            "A lo principal, como se pide; al otrosí, téngase presente.\n",
            "A lo principal, como se pide; al otrosí, téngase presente.",
        ),
        (
            "Atendido el mérito de los autos, se cita a las partes a oír sentencia.\n",
            "Atendido el mérito de los autos, se cita a las partes a oír sentencia.",
        ),
        (
            "Se cita a las partes a oír sentencia.\n",
            "Se cita a las partes a oír sentencia.",
        ),
        (
            "No ha lugar, por improcedente.\nNotifíquese por cédula.\n",
            "No ha lugar, por improcedente. Notifíquese por cédula.",
        ),
    ],
)
def test_resolucion_operative_part(cuerpo, operativa):
    resumen = resumir("Resolución", "Mero trámite", "16", None, _resolucion(cuerpo))

    assert resumen == f"Resolución — Mero trámite (folio 16)\n{operativa}"


def test_resolucion_operative_part_capped_near_600_chars():
    larga = "Téngase presente " + "lo expuesto por la parte ejecutante " * 40 + "."
    resumen = resumir("Resolución", "Téngase presente", None, None, _resolucion(larga))

    cuerpo = resumen.split("\n", 1)[1]
    assert cuerpo.startswith("Téngase presente lo expuesto")
    assert len(cuerpo) <= 600
    assert cuerpo.endswith("…")


def test_text_without_sumilla_or_operative_part_keeps_only_the_prefix():
    texto = "CERTIFICADO\nRegistro de audiencia sin observaciones.\n"

    assert resumir("Actuación", "Certificado", "3", None, texto) == "Actuación — Certificado (folio 3)"


# --- S7.3 prefix and missing text ----------------------------------------------


@pytest.mark.parametrize("texto", [None, "", "   \n\t "])
def test_without_text_prefix_plus_marker(texto):
    resumen = resumir("Resolución", "Cita a oír sentencia", "22", "Discusión", texto)

    assert resumen == (
        "Resolución — Cita a oír sentencia (folio 22, etapa Discusión)\n" + SIN_TEXTO
    )
    assert SIN_TEXTO == "(sin texto del documento)"


def test_prefix_omits_missing_fields_and_collapses_spaces():
    assert resumir(None, "  Ingreso   de  demanda ", None, "  ", None) == (
        "Ingreso de demanda\n(sin texto del documento)"
    )
    assert resumir("Escrito", "Téngase presente", None, "Prueba", None) == (
        "Escrito — Téngase presente (etapa Prueba)\n(sin texto del documento)"
    )


# --- S7.4 cap and determinism --------------------------------------------------


def test_total_length_is_capped_at_1500_chars():
    partes = "; ".join(
        f"{ordinal} OTROSÍ: " + "solicita diligencia probatoria adicional " * 8
        for ordinal in ("PRIMER", "SEGUNDO", "TERCER", "CUARTO", "QUINTO", "SEXTO", "OCTAVO")
    )
    texto = "EN LO PRINCIPAL: Demanda; " + partes + ".\n\nS.J.L."

    resumen = resumir("Escrito", "Demanda " * 50, "1", "Discusión", texto)

    assert RESUMEN_MAX_CHARS == 1500
    assert len(resumen) == 1500
    assert resumen.endswith("…")
    assert len(resumir("Escrito", "x" * 5000, None, None, None)) <= 1500


def test_output_is_deterministic():
    args = ("Escrito", "Opone excepciones", "15", "Excepciones", ESCRITO)

    assert len({resumir(*args) for _ in range(5)}) == 1
    resolucion = _resolucion("A lo principal, como se pide; al otrosí, téngase presente.\n")
    assert resumir("Resolución", "X", "1", None, resolucion) == resumir(
        "Resolución", "X", "1", None, resolucion
    )
