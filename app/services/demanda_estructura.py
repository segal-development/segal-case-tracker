"""Pure helpers that structure a public demand (partes, petitorio, clean text). No RUT is ever kept."""

from __future__ import annotations

import re

_SUFIJO_RE = re.compile(
    r"\s*\((?=[^)]*(?:sin|poder|acredit|amplio|simple|mandato|patrocinio))[^)]*\)\s*$", re.IGNORECASE
)


def _nombre(valor) -> str:
    nombre = re.sub(r"\s+", " ", str(valor or "")).strip()
    prev = None
    while prev != nombre:  # may carry more than one suffix
        prev = nombre
        nombre = _SUFIJO_RE.sub("", nombre).strip()
    return nombre


def caratula_completa(caratulado, litigantes_json) -> str:
    """"DEMANDANTE / DEMANDADO" from the litigantes; PJUD cuts its own carátula at ~25 chars.

    Several demandados end in " y otro" / " y otros". Falls back to the stored carátula.
    """
    partes = partes_desde_litigantes(litigantes_json)
    dtes, ddos = partes["demandantes"], partes["demandados"]
    if not dtes or not ddos:
        return str(caratulado or "")
    resto = len(ddos) - 1
    cola = "" if resto == 0 else (" y otro" if resto == 1 else " y otros")
    return f"{dtes[0]['nombre']} / {ddos[0]['nombre']}{cola}"


def partes_desde_litigantes(litigantes_json) -> dict:
    """DTE. → demandantes, AB.DTE/AP.DTE → representantes, DDO. → demandados (names only)."""
    out: dict = {"demandantes": [], "representantes": [], "demandados": []}
    if not isinstance(litigantes_json, list):
        return out
    for item in litigantes_json:
        if not isinstance(item, dict):
            continue
        code = str(item.get("participante") or "").strip().upper()
        nombre = _nombre(item.get("nombre"))
        if not nombre:
            continue
        persona = item.get("persona") or ""
        base = code.rstrip(".")
        if base == "DTE":
            out["demandantes"].append({"nombre": nombre, "persona": persona})
        elif base in ("AB.DTE", "AP.DTE"):
            out["representantes"].append({"tipo": base[:2], "nombre": nombre})
        elif base == "DDO":
            out["demandados"].append({"nombre": nombre, "persona": persona})
    return out


_ORDINALES = "PRIMER|SEGUNDO|TERCER|CUARTO|QUINTO|SEXTO|S[EÉ]PTIMO|OCTAVO|NOVENO|D[EÉ]CIMO"
_TITULO_RE = re.compile(
    rf"(?<![A-Za-zÁÉÍÓÚáéíóú])(EN\s+LO\s+PRINCIPAL|(?:{_ORDINALES})\s+OTROS[IÍ]|EN\s+EL\s+OTROS[IÍ]|OTROS[IÍ])\s*:",
    re.IGNORECASE,
)
_VENTANA = 2000


def _titulo_canonico(raw: str) -> str:
    t = re.sub(r"\s+", " ", raw.strip()).upper()
    t = t.replace("OTROSI", "OTROSÍ").replace("SEPTIMO", "SÉPTIMO").replace("DECIMO", "DÉCIMO")
    return t


def separar_petitorio(texto) -> list[dict]:
    """Split the summary block at the top ("EN LO PRINCIPAL: …; PRIMER OTROSÍ: …") into items."""
    try:
        if not isinstance(texto, str) or not texto.strip():
            return []
        head = texto[:_VENTANA]
        first = _TITULO_RE.search(head)
        if first is None or not re.match(r"EN\s+LO\s+PRINCIPAL", first.group(1), re.IGNORECASE):
            return []
        rest = head[first.start():]
        # The summary is often wrapped over several lines (seen in real PJUD PDFs, 30/11).
        # Keep adding lines while the previous one does not close with a period, or the
        # next one still carries an OTROSÍ marker; stop at a blank line.
        lineas = rest.split("\n")
        tomadas = [lineas[0]]
        for siguiente in lineas[1:]:
            if not siguiente.strip():
                break
            if tomadas[-1].rstrip().endswith(".") and not _TITULO_RE.search(siguiente):
                break
            tomadas.append(siguiente)
        bloque = "\n".join(tomadas)
        marcas = list(_TITULO_RE.finditer(bloque))
        items: list[dict] = []
        for i, m in enumerate(marcas):
            fin = marcas[i + 1].start() if i + 1 < len(marcas) else len(bloque)
            cuerpo = re.sub(r"\s+", " ", bloque[m.end():fin]).strip()
            cuerpo = re.sub(r"[;\s]+$", "", cuerpo)
            cuerpo = cuerpo.rstrip(".").strip() if i + 1 == len(marcas) or cuerpo.endswith(".") else cuerpo
            items.append({"titulo": _titulo_canonico(m.group(1)), "texto": cuerpo})
        return items
    except Exception:  # never break a save
        return []


# PJUD stamps this notice on the PDF; in the extracted text it is wrapped over lines.
_AVISO_RE = re.compile(
    r"Recuerda\s+que\s+te\s+puedes\s+comunicar\s+con\s+nosotros.{0,200}?"
    r"Escanea\s+el\s+c[oó]digo(?:\s+y\s+te\s+podremos\s+atender)?[^.]{0,80}\.?",
    re.IGNORECASE | re.DOTALL,
)


def limpiar_texto(texto):
    """Remove the PJUD notice paragraph and trailing whitespace."""
    if texto is None:
        return None
    t = _AVISO_RE.sub("", str(texto))
    t = "\n".join(line.rstrip() for line in t.splitlines())
    t = re.sub(r"\n{3,}", "\n\n", t)
    return t.strip()


def _linea(patron: str, texto) -> str | None:
    if not isinstance(texto, str):
        return None
    m = re.search(patron, texto, re.IGNORECASE | re.MULTILINE)
    valor = m.group(1).strip() if m else ""
    return valor or None


def extraer_materia(texto) -> str | None:
    return _linea(r"^[ \t]*Materia[ \t]*:[ \t]*(.+)$", texto)


def extraer_procedimiento(texto) -> str | None:
    return _linea(r"^[ \t]*Procedimiento[ \t]*:[ \t]*(.+)$", texto)


def extraer_documento_codigo(texto) -> str | None:
    return _linea(r"^[ \t]*C[oó]d(?:igo|\.)?[ \t]+(?:del?[ \t]+)?documento[ \t]*:[ \t]*([A-Za-z0-9][\w\-/.]*)[ \t]*$", texto)


# --- S24.3 monto -------------------------------------------------------------------------------
# The number must end where the text's number ends: no digit next, and no "."/"," followed by a digit
# (decimals, odd grouping). Otherwise backtracking would return a truncated prefix ("1234.50" -> 123).
_NUM = r"(\d{1,3}(?:\.\d{3})+|\d+)(?!\d|[.,]\d)"
_MONTO_RE = re.compile(
    r"(?:suma|cantidad|monto)\s+(?:total\s+)?(?:de|ascendente\s+a)\s*"
    rf"(?:\$\s*{_NUM}|{_NUM}\s*pesos)",
    re.IGNORECASE,
)


def extraer_monto(texto) -> int | None:
    """Main amount claimed ("la suma de $ 1.234.567"), CLP as int. ``None`` when absent; never guesses."""
    try:
        if not isinstance(texto, str) or not texto.strip():
            return None
        m = _MONTO_RE.search(texto)
        if m is None:
            return None
        valor = int((m.group(1) or m.group(2)).replace(".", ""))
        return valor or None
    except Exception:  # never break a save
        return None


# --- S24.1 Excel party columns -------------------------------------------------------------------
def _por_codigo(items, codigo: str) -> list[dict]:
    out = []
    for it in items if isinstance(items, list) else []:
        if not isinstance(it, dict):
            continue
        code = str(it.get("participante") or it.get("rol") or "").strip().upper().rstrip(".")
        if code == codigo and _nombre(it.get("nombre")):
            out.append(it)
    return out


def litigantes_desde_caratula(caratulado) -> list[dict]:
    """S28.1: names-only parties of a candidate not confirmed yet, from "DEMANDANTE/DEMANDADO".

    Only when the carátula splits into exactly two non-empty sides; otherwise ``[]`` (never guessed).
    PJUD cuts its listing carátula at ~25 chars, so a name may be truncated until the modal is read.
    """
    lados = [_nombre(x) for x in str(caratulado or "").split("/")]
    if len(lados) != 2 or not all(lados):
        return []
    return [
        {"participante": "DTE.", "persona": "", "nombre": lados[0]},
        {"participante": "DDO.", "persona": "", "nombre": lados[1]},
    ]


# --- S31 Excel in the extractor's "Listado" format ------------------------------------------------
HOJA_LISTADO = "Listado"
COLUMNAS_LISTADO = (
    "RUT DEMANDADO", "DV DEMANDADO", "NOMBRE DEMANDADO", "RUT DEMANDANTE", "NOMBRE DEMANDANTE", "URL PDF", "MONTO",
)
_RUT_RE = re.compile(r"^(\d{1,8})-?([\dK])$")


def separar_rut(rut) -> tuple[str, str]:
    """S31.2: "12.345.678-k" → ("12345678", "K"). Anything that is not a RUT → ("", ""), never guessed."""
    m = _RUT_RE.match(re.sub(r"[.\s]", "", str(rut or "")).upper())
    return (m.group(1), m.group(2)) if m else ("", "")


def _primera(items, codigo: str) -> dict:
    partes = _por_codigo(items, codigo)
    return partes[0] if partes else {}


def fila_listado(litigantes_json, partes_rut, *, con_rut: bool, url_pdf: str | None, monto) -> dict[str, str]:
    """S31: one text row per causa from its first demandado and first demandante.

    Names come from the litigantes; RUTs from the stored parties, only when ``con_rut`` (S31.5).
    ``MONTO`` is digits only, ``"0"`` when unknown (S31.4). An unknown party leaves its cells empty.
    """
    rut_ddo, dv_ddo = separar_rut(_primera(partes_rut, "DDO").get("rut")) if con_rut else ("", "")
    rut_dte = "".join(separar_rut(_primera(partes_rut, "DTE").get("rut"))) if con_rut else ""
    valores = (
        rut_ddo,
        dv_ddo,
        _nombre(_primera(litigantes_json, "DDO").get("nombre")),
        rut_dte,
        _nombre(_primera(litigantes_json, "DTE").get("nombre")),
        url_pdf or "",
        re.sub(r"\D", "", str(monto or "")) or "0",
    )
    return dict(zip(COLUMNAS_LISTADO, valores, strict=True))


def partes_para_excel(litigantes_json, partes_rut, *, con_rut: bool) -> dict:
    """Names (from litigantes) and RUTs (from the stored parties, only when ``con_rut``) joined " / "."""
    out = {}
    for clave, codigo in (("demandado", "DDO"), ("demandante", "DTE")):
        nombres = [_nombre(p.get("nombre")) for p in _por_codigo(litigantes_json, codigo)]
        ruts = [str(p.get("rut") or "").strip() for p in _por_codigo(partes_rut, codigo)] if con_rut else []
        out[f"rut_{clave}"] = " / ".join(r for r in ruts if r)
        out[f"nombre_{clave}"] = " / ".join(nombres)
    return out
