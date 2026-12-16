"""Rule-based Spanish summary (``resumen``) of a PJUD movement, for the Sysgal feed (S7).

Pure and deterministic: no DB, no I/O, no AI. It only quotes or condenses what is
there:

* S7.3 prefix with the PJUD fields: ``"<trámite> — <descripción> (folio N, etapa X)"``.
* S7.1 escritos: the sumilla at the top ("EN LO PRINCIPAL: …; PRIMER OTROSÍ: …"),
  one line per part. Parsing is shared with the public demandas
  (:func:`app.services.demanda_estructura.separar_petitorio`).
* S7.2 resoluciones: the operative part, from the first sentence that opens with a
  typical resolution formula ("Téngase", "A lo principal", "Se cita", "No ha lugar"…),
  capped at about 600 chars.
* No text (no document, or a scanned PDF): the prefix plus ``SIN_TEXTO``.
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
SIN_TEXTO = "(sin texto del documento)"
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


_FORMULA_RE = re.compile(
    r"(?<![\wÁÉÍÓÚÑáéíóúñ])(?:"
    + "|".join(_patron(f) for f in sorted(set(_FORMULAS), key=len, reverse=True))
    + r")(?![\wÁÉÍÓÚÑáéíóúñ])",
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


def _prefijo(tramite, descripcion, folio, etapa) -> str:
    cabeza = " — ".join(p for p in (_limpio(tramite), _limpio(descripcion)) if p)
    datos = []
    if _limpio(folio):
        datos.append(f"folio {_limpio(folio)}")
    if _limpio(etapa):
        datos.append(f"etapa {_limpio(etapa)}")
    if datos:
        cabeza = f"{cabeza} ({', '.join(datos)})" if cabeza else f"({', '.join(datos)})"
    return cabeza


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


def resumir(tramite, descripcion, folio, etapa, texto) -> str:
    """Deterministic summary of one movement from its PJUD fields and document text."""
    prefijo = _prefijo(tramite, descripcion, folio, etapa)
    if not isinstance(texto, str) or not texto.strip():
        cuerpo = SIN_TEXTO
    else:
        cuerpo = _sumilla(texto) or _operativa(texto)
    resumen = f"{prefijo}\n{cuerpo}" if cuerpo else prefijo
    if len(resumen) > RESUMEN_MAX_CHARS:
        resumen = resumen[: RESUMEN_MAX_CHARS - len(ELLIPSIS)] + ELLIPSIS
    return resumen


def corresponde_resumen(created_at: datetime | None, desde: datetime | None) -> bool:
    """S7.5 gate: only movements stored at/after the activation (naive UTC) get a summary."""
    return desde is not None and created_at is not None and created_at >= desde
