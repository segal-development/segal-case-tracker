"""S7/S9: rule-based ``resumen`` of a PJUD movement (no AI, no DB, no I/O).

S9 (Sysgal, 18/12): the resumen carries only the document's content (sumilla or
operative part), an optional final "Plazo: ..." line, and is None without content.

Every sample is invented: names, RUTs and ROLs belong to nobody.
"""

import pytest

from app.services.resumen_movimiento import RESUMEN_MAX_CHARS, resumir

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


# --- S9.1 content only, no PJUD prefix -----------------------------------------


@pytest.mark.parametrize(
    "texto",
    [ESCRITO, _resolucion("Téngase presente el patrocinio y poder conferido a la abogada.\n")],
)
def test_no_prefix_with_pjud_fields(texto):
    resumen = resumir("Trámite Ficticio", "Descripción Ficticia", "915", "Etapa Ficticia", texto)

    assert resumen
    for campo in ("Trámite Ficticio", "Descripción Ficticia", "915", "folio", "Etapa Ficticia", "etapa"):
        assert campo not in resumen
    assert " — " not in resumen
    assert "(sin texto del documento)" not in resumen


# --- S7.1 / S9.1 sumilla of an escrito -----------------------------------------


def test_escrito_gives_its_sumilla_only():
    resumen = resumir("Escrito", "Opone excepciones", "15", "Excepciones", ESCRITO)

    assert resumen == (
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

    assert resumen.split("\n") == partes


# --- S7.2 / S9.1 operative part of a resolución --------------------------------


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
def test_resolucion_gives_its_operative_part_only(cuerpo, operativa):
    resumen = resumir("Resolución", "Mero trámite", "16", None, _resolucion(cuerpo))

    assert resumen == operativa


def test_resolucion_operative_part_capped_near_600_chars():
    larga = "Téngase presente " + "lo expuesto por la parte ejecutante " * 40 + "."
    resumen = resumir("Resolución", "Téngase presente", None, None, _resolucion(larga))

    assert resumen.startswith("Téngase presente lo expuesto")
    assert len(resumen) <= 600
    assert resumen.endswith("…")


# --- S9.2 plazo line ------------------------------------------------------------


@pytest.mark.parametrize(
    "cuerpo, plazo",
    [
        (  # plazo de N días, digits
            "Como se pide, se concede a la parte ejecutante un plazo de 10 días para acompañar "
            "el título.\n",
            "plazo de 10 días",
        ),
        (  # plazo de N días, words and no accent
            "Se accede a lo solicitado, con un plazo de cinco dias para su cumplimiento.\n",
            "plazo de cinco dias",
        ),
        (  # dentro del plazo de N (N) días hábiles
            "Téngase por interpuesta la demanda. Traslado al demandado para que la conteste "
            "dentro del plazo de diez (10) días hábiles.\n",
            "dentro del plazo de diez (10) días hábiles",
        ),
        (  # dentro de N días hábiles, word wrapped across lines
            "Como se pide, acompáñese la escritura de mandato dentro de tres\ndías hábiles.\n",
            "dentro de tres días hábiles",
        ),
        (  # dentro de N días, digits
            "Se ordena a la parte demandante consignar los gastos dentro de 5 días.\n",
            "dentro de 5 días",
        ),
        (  # dentro de tercero día
            "A lo principal, téngase por opuestas las excepciones; traslado al ejecutante "
            "para que las conteste dentro de tercero día.\n",
            "dentro de tercero día",
        ),
        (  # dentro del quinto día
            "Se tiene por evacuado el informe pericial. Las partes podrán objetarlo "
            "dentro del quinto día.\n",
            "dentro del quinto día",
        ),
        (  # uppercase, décimo without accent
            "Se cita a las partes a audiencia de conciliación, la que deberá solicitarse "
            "DENTRO DE DECIMO DIA.\n",
            "DENTRO DE DECIMO DIA",
        ),
    ],
)
def test_explicit_deadline_adds_a_final_plazo_line(cuerpo, plazo):
    resumen = resumir("Resolución", "Traslado", "21", "Discusión", _resolucion(cuerpo))

    lineas = resumen.split("\n")
    assert len(lineas) == 2
    assert lineas[0].startswith(cuerpo.split(" ", 1)[0])
    assert lineas[-1] == f"Plazo: {plazo}"


@pytest.mark.parametrize(
    "cuerpo",
    [
        "Téngase presente el patrocinio y poder conferido a la abogada.\n",
        "Se fija audiencia de prueba para el quinto día hábil siguiente a la última "
        "notificación.\n",
    ],
)
def test_text_without_a_deadline_gets_no_plazo_line(cuerpo):
    resumen = resumir("Resolución", "Mero trámite", "16", None, _resolucion(cuerpo))

    assert "\n" not in resumen
    assert "Plazo" not in resumen


# --- S9.3 None without content ------------------------------------------------


@pytest.mark.parametrize("texto", [None, "", "   \n\t "])
def test_no_text_gives_none(texto):
    assert resumir("Resolución", "Cita a oír sentencia", "22", "Discusión", texto) is None


@pytest.mark.parametrize(
    "texto",
    [
        "CERTIFICADO\nRegistro de audiencia sin observaciones.\n",
        # a deadline alone, without a sumilla or an operative part, is not a resumen
        "ACTA\nSe deja constancia que el plazo de 5 días venció sin presentación de escritos.\n",
    ],
)
def test_text_without_sumilla_or_operative_part_gives_none(texto):
    assert resumir("Actuación", "Certificado", "3", None, texto) is None


# --- S7.4 cap and determinism --------------------------------------------------


def test_total_length_is_capped_at_1500_chars_keeping_the_plazo_line():
    partes = "; ".join(
        f"{ordinal} OTROSÍ: " + "solicita diligencia probatoria adicional " * 8
        for ordinal in ("PRIMER", "SEGUNDO", "TERCER", "CUARTO", "QUINTO", "SEXTO", "OCTAVO")
    )
    texto = "EN LO PRINCIPAL: Demanda; " + partes + ".\n\nS.J.L."

    resumen = resumir("Escrito", "Demanda", "1", "Discusión", texto)

    assert RESUMEN_MAX_CHARS == 1500
    assert len(resumen) == 1500
    assert resumen.endswith("…")

    con_plazo = resumir("Escrito", "Demanda", "1", None, texto + "\nPido se cite dentro de quinto día.")
    assert len(con_plazo) == 1500
    assert con_plazo.endswith("…\nPlazo: dentro de quinto día")


def test_output_is_deterministic():
    args = ("Escrito", "Opone excepciones", "15", "Excepciones", ESCRITO)

    assert len({resumir(*args) for _ in range(5)}) == 1
    resolucion = _resolucion("Traslado, dentro de quinto día. Notifíquese.\n")
    assert resumir("Resolución", "X", "1", None, resolucion) == resumir(
        "Resolución", "X", "1", None, resolucion
    )
