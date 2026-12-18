"""Rule-based Spanish summary (``resumen``) of a PJUD movement, for the Sysgal feed (S7, S9).

Pure and deterministic: no DB, no I/O, no AI. It only quotes or condenses what the
document says, never the PJUD fields (S9.1: Sysgal already shows them):

* S7.1 escritos: the sumilla at the top ("EN LO PRINCIPAL: …; PRIMER OTROSÍ: …"),
  one line per part. Parsing is shared with the public demandas
  (:func:`app.services.demanda_estructura.separar_petitorio`).
* S7.2 resoluciones: the operative part, from the first sentence that opens with a
  typical resolution formula ("Téngase", "A lo principal", "Se cita", "No ha lugar"…),
  capped at about 600 chars.
* S9.2 an explicit deadline in the text adds a final ``"Plazo: <phrase as found>"`` line.
  The phrase is quoted, never turned into a date.
* S9.3 no text (no document, a scanned PDF) or nothing extracted: ``None``.
* S7.4 the whole summary is at most ``RESUMEN_MAX_CHARS``.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime

from app.services.demanda_estructura import limpiar_texto, separar_petitorio

RESUMEN_MAX_CHARS = 1500
OPERATIVA_MAX_CHARS = 600
PARTE_MAX_CHARS = 300
PLAZO_PREFIJO = "Plazo: "
ELLIPSIS = "…"

# Formulas a resolution opens its operative part with (accent-insensitive).
_FORMULAS = (
    "tengase", "tenganse", "se tiene", "se tienen", "a lo principal", "al principal",
    "se cita", "citese", "se accede", "accedase", "no ha lugar", "ha lugar",
    "como se pide", "traslado", "despachese", "se declara", "declarase",
    "notifiquese", "atendido", "proveyendo", "se resuelve", "se ordena", "oficiese",
    "certifiquese", "se fija", "se rechaza", "se acoge", "estese", "agreguese",
    "por cumplido", "por evacuado", "por acompañado", "por acompañados",
    "por interpuesto", "por opuestas", "por opuesta", "dese", "desele", "pasen los autos",
)
_VOCALES = {"a": "[aá]", "e": "[eé]", "i": "[ií]", "o": "[oó]", "u": "[uúü]"}


def _sin_acentos(texto: str) -> str:
    return "".join(
        c for c in unicodedata.normalize("NFD", texto) if unicodedata.category(c) != "Mn"
    )


def _patron(formula: str) -> str:
    base = _sin_acentos(formula)
    return r"\s+".join(
        "".join(_VOCALES.get(c, re.escape(c)) for c in palabra) for palabra in base.split()
    )


def _alternativas(palabras) -> str:
    """Accent-insensitive regex alternation, longest first so "tercero" beats "tercer"."""
    return "|".join(_patron(p) for p in sorted(set(palabras), key=len, reverse=True))


_FORMULA_RE = re.compile(
    r"(?<![\wÁÉÍÓÚÑáéíóúñ])(?:" + _alternativas(_FORMULAS) + r")(?![\wÁÉÍÓÚÑáéíóúñ])",
    re.IGNORECASE,
)

# S9.2 explicit deadlines: "plazo de 10 días", "dentro del plazo de diez (10) días hábiles",
# "dentro de tres días hábiles", "dentro de tercero/quinto/décimo día". Digits or words.
_NUMEROS = (
    "un", "uno", "dos", "tres", "cuatro", "cinco", "seis", "siete", "ocho", "nueve", "diez",
    "once", "doce", "trece", "catorce", "quince", "dieciseis", "diecisiete", "dieciocho",
    "diecinueve", "veinte", "veintiun", "veintiuno", "veintidos", "veintitres",
    "veinticuatro", "veinticinco", "veintiseis", "veintisiete", "veintiocho", "veintinueve",
    "treinta", "cuarenta", "cincuenta", "sesenta", "noventa",
)
_ORDINALES = (
    "primer", "primero", "segundo", "tercer", "tercero", "cuarto", "quinto", "sexto",
    "septimo", "setimo", "octavo", "noveno", "decimo",
)
_NUM = rf"(?:\d{{1,3}}|{_alternativas(_NUMEROS)})"
_CANTIDAD = rf"{_NUM}(?:\s*\(\s*{_NUM}\s*\))?"
_DIAS = r"d[ií]as?(?:\s+(?:h[aá]biles|corridos))?"
_PLAZO_RE = re.compile(
    r"(?<![\wÁÉÍÓÚÑáéíóúñ])(?:"
    rf"(?:dentro\s+del?\s+)?(?:plazo|t[eé]rmino)\s+"
    rf"(?:(?:legal|fatal|com[uú]n|perentorio|improrrogable)\s+)?de\s+{_CANTIDAD}\s+{_DIAS}"
    rf"|dentro\s+de(?:\s+los)?\s+{_CANTIDAD}\s+{_DIAS}"
    rf"|dentro\s+del?\s+(?:{_alternativas(_ORDINALES)})\s+d[ií]a(?:\s+h[aá]bil)?"
    r")(?![\wÁÉÍÓÚÑáéíóúñ])",
    re.IGNORECASE,
)
# What precedes an operative opening on the same line: nothing, a sentence end,
# or the "Santiago, doce de diciembre de dos mil veinticinco" date line.
_INICIO_PREVIO_RE = re.compile(
    r"(?:^|[.:]|\bdos\s+mil(?:\s+[a-záéíóúñ]+)?|\b\d{4})\s*$", re.IGNORECASE
)
# Sentences that end the operative part: signature, notification, PJUD banners, header.
_FIN_RE = re.compile(
    r"provey[oó]|resolvi[oó]|\bdict[oó]\b|se\s+notific[oó]|notifiqu[eé]\b|\bcertifico\b"
    r"|hora\s+visualizada|firma\s+electr[oó]nica|nomenclatura|causa\s+rol|caratulado"
    r"|\b[A-Z]-\d+-\d{4}\b",
    re.IGNORECASE,
)
_FRASE_RE = re.compile(r"(?<=[.])\s+(?=[A-ZÁÉÍÓÚÑ¿¡])")


def _limpio(valor) -> str:
    return re.sub(r"\s+", " ", str(valor or "")).strip()


def _cortar(texto: str, maximo: int) -> str:
    """At most ``maximo`` chars; a cut text ends with the ellipsis, at a word boundary."""
    if len(texto) <= maximo:
        return texto
    corte = texto[: maximo - len(ELLIPSIS)]
    espacio = corte.rfind(" ")
    if espacio > maximo // 2:
        corte = corte[:espacio]
    return corte.rstrip(" ,;:") + ELLIPSIS


def _sumilla(texto: str) -> str | None:
    """S7.1: "En lo principal: …;\\nPrimer otrosí: …" or None when there is no sumilla."""
    partes = [p for p in separar_petitorio(texto) if p.get("texto")]
    if not partes:
        return None
    lineas = [
        f"{p['titulo'].capitalize()}: {_cortar(p['texto'], PARTE_MAX_CHARS)}" for p in partes
    ]
    return ";\n".join(lineas)


def _operativa(texto: str) -> str | None:
    """S7.2: the sentences from the first operative formula, up to the signature."""
    limpio = limpiar_texto(texto) or ""
    for match in _FORMULA_RE.finditer(limpio):
        if not match.group(0)[0].isupper():
            continue  # a wrapped line continuing a sentence, not an opening
        linea_previa = limpio[: match.start()].rsplit("\n", 1)[-1]
        if not _INICIO_PREVIO_RE.search(linea_previa):
            continue
        frases: list[str] = []
        largo = 0
        for frase in _FRASE_RE.split(_limpio(limpio[match.start():])):
            if _FIN_RE.search(frase):
                break
            if frases and largo + 1 + len(frase) > OPERATIVA_MAX_CHARS:
                break
            frases.append(frase)
            largo += len(frase) + (1 if len(frases) > 1 else 0)
        if frases:
            return _cortar(" ".join(frases), OPERATIVA_MAX_CHARS)
    return None


def _plazo(texto: str) -> str | None:
    """S9.2: the first explicit deadline phrase, as found (spacing collapsed), or None."""
    match = _PLAZO_RE.search(_limpio(texto))
    return match.group(0) if match else None


def tiene_plazo(resumen: str | None) -> bool:
    """Whether a stored resumen ends with the S9.2 plazo line."""
    return bool(resumen) and "\n" in resumen and resumen.rsplit("\n", 1)[1].startswith(PLAZO_PREFIJO)


def resumir(tramite, descripcion, folio, etapa, texto) -> str | None:
    """Deterministic summary of one movement's document text, or None (S9.3).

    The PJUD fields (``tramite``, ``descripcion``, ``folio``, ``etapa``) are accepted so
    every caller passes the same movement, but they are never repeated (S9.1).
    """
    if not isinstance(texto, str) or not texto.strip():
        return None
    cuerpo = _sumilla(texto) or _operativa(texto)
    if not cuerpo:
        return None
    plazo = _plazo(texto)
    cola = f"\n{PLAZO_PREFIJO}{plazo}" if plazo else ""
    maximo = RESUMEN_MAX_CHARS - len(cola)
    if len(cuerpo) > maximo:
        cuerpo = cuerpo[: maximo - len(ELLIPSIS)] + ELLIPSIS
    return cuerpo + cola


def corresponde_resumen(created_at: datetime | None, desde: datetime | None) -> bool:
    """S7.5 gate: only movements stored at/after the activation (naive UTC) get a summary."""
    return desde is not None and created_at is not None and created_at >= desde
