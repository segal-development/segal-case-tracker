"""Public, no-auth read of the causas found without demandado lawyer (secret link).

Mounted directly in ``app.main`` (outside ``api_router``/``procurador_gate``).
The token is a path param named ``token`` (redacted by the activity audit) and is never logged.
"""

import hashlib
import hmac
import logging
from datetime import date, datetime, timedelta
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import func, or_
from sqlalchemy.orm import Session, sessionmaker

from app.api.deps import get_db
from app.config import settings
from app.models.busqueda_publica import ESTADOS_ACTIVOS, TODOS, BusquedaPublica, BusquedaPublicaDemanda
from app.models.demanda_publica import CON_ABOGADO, CONFIRMADA, POR_CONFIRMAR, DemandaPublica, pdf_estado
from app.models.public_link_token import PURPOSE_DEMANDAS_PUBLICAS, PublicLinkToken
from app.models.tribunal_publico import TribunalPublico
from app.services import demanda_estructura as de
from app.services import demandas_zip as dz
from app.services import storage_service
from app.services import pjud_busqueda_fecha as busqueda_svc

logger = logging.getLogger(__name__)

router = APIRouter()

INVALID_DETAIL = "Link no válido."
_HEADERS = {"X-Robots-Tag": "noindex, nofollow", "Cache-Control": "no-store"}


def _no_index(response: Response) -> None:
    for k, v in _HEADERS.items():
        response.headers[k] = v


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _invalid() -> HTTPException:
    return HTTPException(status_code=404, detail=INVALID_DETAIL, headers=_HEADERS)


#: S28.4 filter ``estado_confirmacion``: "todas" (default) | "confirmadas" | "por_confirmar".
EstadoConfirmacion = Literal["todas", "confirmadas", "por_confirmar"]


def _visibles(query, estado_confirmacion: str | None = None):
    """S28.2: ``con_abogado`` causas never appear; optionally only one confirmation state."""
    query = query.filter(DemandaPublica.estado_confirmacion != CON_ABOGADO)
    if estado_confirmacion == "confirmadas":
        query = query.filter(DemandaPublica.estado_confirmacion == CONFIRMADA)
    elif estado_confirmacion == "por_confirmar":
        query = query.filter(DemandaPublica.estado_confirmacion == POR_CONFIRMAR)
    return query


def _validate_token(db: Session, token: str) -> PublicLinkToken:
    digest = hash_token(token)
    row = (
        db.query(PublicLinkToken)
        .filter(
            PublicLinkToken.token_hash == digest,
            PublicLinkToken.purpose == PURPOSE_DEMANDAS_PUBLICAS,
        )
        .first()
    )
    if row is None or row.revoked_at is not None or not hmac.compare_digest(row.token_hash, digest):
        raise _invalid()
    row.last_used_at = datetime.utcnow()
    db.commit()
    return row


def _filtrar_pantalla(query, desde: date | None, hasta: date | None, q: str | None):
    """Screen filters shared by the list and the Excel export: fecha de ingreso range and text."""
    if desde is not None:
        query = query.filter(DemandaPublica.fecha_ingreso >= desde)
    if hasta is not None:
        query = query.filter(DemandaPublica.fecha_ingreso <= hasta)
    if q and q.strip():
        like = f"%{q.strip()}%"
        query = query.filter(
            or_(
                DemandaPublica.rol.ilike(like),
                DemandaPublica.caratulado.ilike(like),
                DemandaPublica.tribunal.ilike(like),
            )
        )
    return query


@router.get("/demandas/{token}")
def listar_demandas(
    token: str,
    response: Response,
    desde: date | None = Query(None),
    hasta: date | None = Query(None),
    q: str | None = Query(None),
    busqueda_id: int | None = Query(None),
    estado: Literal["nuevas", "vistas"] | None = Query(None),
    estado_confirmacion: EstadoConfirmacion | None = Query(None),
    page: int = Query(1, ge=1),
    per_page: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db),
):
    _no_index(response)
    _validate_token(db, token)
    query = _visibles(db.query(DemandaPublica), estado_confirmacion)
    if busqueda_id is not None:
        query = query.filter(
            DemandaPublica.id.in_(
                db.query(BusquedaPublicaDemanda.demanda_id).filter(BusquedaPublicaDemanda.busqueda_id == busqueda_id)
            )
        )
    query = _filtrar_pantalla(query, desde, hasta, q)
    creada_at = None
    if busqueda_id is not None:
        creada_at = db.query(BusquedaPublica.creada_at).filter(BusquedaPublica.id == busqueda_id).scalar()
    # One aggregate query: every filter except ``estado``; ``vista_at`` NULL = nueva.
    todas, vistas = query.with_entities(func.count(DemandaPublica.id), func.count(DemandaPublica.vista_at)).one()
    conteos = {"todas": todas, "nuevas": todas - vistas, "vistas": vistas}
    if estado == "nuevas":
        query = query.filter(DemandaPublica.vista_at.is_(None))
    elif estado == "vistas":
        query = query.filter(DemandaPublica.vista_at.isnot(None))
    total = conteos[estado or "todas"]
    rows = (
        query.order_by(DemandaPublica.fecha_ingreso.desc(), DemandaPublica.id.desc())
        .offset((page - 1) * per_page)
        .limit(per_page)
        .all()
    )
    return {
        "items": [
            {
                "id": d.id,
                "rol": d.rol,
                "tribunal": d.tribunal,
                "caratulado": de.caratula_completa(d.caratulado, d.litigantes),
                "fecha_ingreso": d.fecha_ingreso,
                "encontrada_at": d.encontrada_at,
                "tiene_texto": bool(d.texto_demanda),
                "vista": d.vista_at is not None,
                "nueva": creada_at is not None and d.encontrada_at is not None and d.encontrada_at >= creada_at,
                "estado_confirmacion": d.estado_confirmacion,
                "pdf_estado": pdf_estado(d),  # S29.4
            }
            for d in rows
        ],
        "total": total,
        "conteos": conteos,
        "page": page,
        "per_page": per_page,
    }


MAX_DIAS = 31
CONFLICT_DETAIL = "Ya hay una búsqueda en curso. Espera a que termine."


def _chile_today() -> date:
    return datetime.now(ZoneInfo("America/Santiago")).date()


# S28.3 priorities: bounded so a request cannot load the station's matching (verifier A1).
_Prioridad = Annotated[list[Annotated[str, StringConstraints(max_length=200)]], Field(max_length=50)]


class BusquedaIn(BaseModel):
    desde: date
    hasta: date
    tribunales: list[str]
    # S28.3: optional confirmation priorities.
    prioridad_tribunales: _Prioridad | None = None
    prioridad_demandantes: _Prioridad | None = None


class PrioridadIn(BaseModel):
    """S28.3: a field left out keeps its value; ``[]`` clears it."""

    prioridad_tribunales: _Prioridad | None = None
    prioridad_demandantes: _Prioridad | None = None


def _unprocessable(detail: str) -> HTTPException:
    return HTTPException(status_code=422, detail=detail, headers=_HEADERS)


def _prioridad_tribunales(db: Session, valores: list[str] | None) -> list[str] | None:
    """Catalogue values, deduplicated; 422 "Tribunal no válido: <v>" otherwise (same as the search)."""
    if valores is None:
        return None
    limpios = list(dict.fromkeys(v.strip() for v in valores if v and v.strip()))
    if limpios:
        catalogo = {v for (v,) in db.query(TribunalPublico.value).filter(TribunalPublico.value.in_(limpios))}
        for v in limpios:
            if v not in catalogo:
                raise _unprocessable(f"Tribunal no válido: {v}")
    return limpios


def _prioridad_demandantes(textos: list[str] | None) -> list[str] | None:
    """Trimmed, non-empty, deduplicated case-insensitively (first spelling kept)."""
    if textos is None:
        return None
    vistos: dict[str, str] = {}
    for t in textos:
        limpio = " ".join(str(t or "").split())
        if limpio and limpio.lower() not in vistos:
            vistos[limpio.lower()] = limpio
    return list(vistos.values())


def _progreso_vacio() -> dict:
    return {"total": 0, "confirmadas": 0, "con_pdf": 0, "pendientes": 0}


def _sumar_progreso(p: dict, estado: str, clave: str | None, sin_marca: bool, con_pdf: bool) -> None:
    """S32.5/S33: ``total`` every linked C causa (con_abogado included: reviewed), ``confirmadas`` the
    confirmed sin abogado, ``con_pdf`` those with a stored PDF (with or without a lawyer, S33.3),
    ``pendientes`` what the station still has to do: a candidate and, while the S32.6 switch is on, a
    reviewed causa without a PDF. A marked row (``sin_marca`` false: PDF "" or ``partes_rut`` []) is never
    retried, so never pending (B1). Rows in backoff are still pending."""
    p["total"] += 1
    p["confirmadas"] += 1 if estado == CONFIRMADA else 0
    p["con_pdf"] += 1 if clave else 0
    if estado == POR_CONFIRMAR:
        p["pendientes"] += 1 if sin_marca else 0
    else:
        p["pendientes"] += 1 if con_pdf and clave is None and sin_marca else 0


def _conteos_busquedas(db: Session, ids: list[int]) -> dict[int, dict]:
    """Per search: nuevas, sin_revisar, one count per confirmation state and the S32.5 ``progreso``,
    in one grouped query. Only C causas count (S33.1).

    ``nuevas`` and ``sin_revisar`` never count ``con_abogado`` causas (S28.2).
    """
    out = {i: {"nuevas": 0, "sin_revisar": 0, "confirmadas": 0, "por_confirmar": 0, "con_abogado": 0,
               "progreso": _progreso_vacio()} for i in ids}
    if not ids:
        return out
    con_pdf = busqueda_svc.pdf_automatico_activo(db)
    for bid, creada, vista, encontrada, estado, clave, sin_marca in (
        db.query(
            BusquedaPublicaDemanda.busqueda_id,
            BusquedaPublica.creada_at,
            DemandaPublica.vista_at,
            DemandaPublica.encontrada_at,
            DemandaPublica.estado_confirmacion,
            DemandaPublica.pdf_storage_key,
            busqueda_svc.sin_marca_sql(),  # the station's own has-work predicate
        )
        .join(BusquedaPublica, BusquedaPublica.id == BusquedaPublicaDemanda.busqueda_id)
        .join(DemandaPublica, DemandaPublica.id == BusquedaPublicaDemanda.demanda_id)
        .filter(BusquedaPublicaDemanda.busqueda_id.in_(ids), busqueda_svc.rol_c_sql())
        .all()
    ):
        c = out[bid]
        _sumar_progreso(c["progreso"], estado, clave, bool(sin_marca), con_pdf)
        if estado == CON_ABOGADO:
            c["con_abogado"] += 1
            continue
        c["confirmadas" if estado == CONFIRMADA else "por_confirmar"] += 1
        if vista is None:
            c["sin_revisar"] += 1
        if encontrada is not None and creada is not None and encontrada >= creada:
            c["nuevas"] += 1
    return out


def _busqueda_dict(b: BusquedaPublica, conteos: dict, activa_id: int | None) -> dict:
    return {
        "id": b.id,
        "desde": b.desde,
        "hasta": b.hasta,
        "tribunales": b.tribunales,
        "estado": b.estado,
        "tribunales_total": b.tribunales_total,
        "tribunales_revisados": b.tribunales_revisados,
        "tribunales_fallidos": b.tribunales_fallidos or 0,
        "encontradas": b.encontradas,
        "guardadas": b.guardadas,
        "nuevas": conteos["nuevas"],
        "sin_revisar": conteos["sin_revisar"],
        # S28.1: counts per confirmation state (``encontradas`` = confirmadas + por_confirmar).
        "confirmadas": conteos["confirmadas"],
        "por_confirmar": conteos["por_confirmar"],
        "con_abogado": conteos["con_abogado"],
        "prioridad_tribunales": list(b.prioridad_tribunales or []),
        "prioridad_demandantes": list(b.prioridad_demandantes or []),
        "creada_at": b.creada_at,
        "iniciada_at": b.iniciada_at,
        "pausa_hasta": b.pausa_hasta,
        "terminada_at": b.terminada_at,
        # S32.5: the search the station is working now, and how far it is.
        "activa": b.id == activa_id,
        "progreso": conteos["progreso"],
        # S33.4: the search's ZIP (null until asked). The storage key is never exposed.
        "zip_estado": b.zip_estado,
        "zip_generado_at": b.zip_generado_at,
        "zip_bytes": b.zip_bytes,
        "zip_pdfs": b.zip_pdfs,
    }


def _activa_id(db: Session) -> int | None:
    b = busqueda_svc.busqueda_activa(db)
    return b.id if b is not None else None


def _busqueda_out(db: Session, b: BusquedaPublica) -> dict:
    return _busqueda_dict(b, _conteos_busquedas(db, [b.id])[b.id], _activa_id(db))


TODOS_NOMBRE = "Todos los tribunales"


@router.get("/demandas/{token}/busquedas")
def listar_busquedas(token: str, response: Response, db: Session = Depends(get_db)):
    _no_index(response)
    _validate_token(db, token)
    busquedas = db.query(BusquedaPublica).order_by(BusquedaPublica.creada_at.desc(), BusquedaPublica.id.desc()).all()
    if not busquedas:
        return {"items": []}
    # One grouped query, independent of the number of searches.
    conteos = _conteos_busquedas(db, [b.id for b in busquedas])
    activa_id = _activa_id(db)
    valores = {v for b in busquedas for v in (b.tribunales or []) if v != TODOS}
    nombres = (
        dict(db.query(TribunalPublico.value, TribunalPublico.nombre).filter(TribunalPublico.value.in_(valores)).all())
        if valores
        else {}
    )
    items = []
    for b in busquedas:
        d = _busqueda_dict(b, conteos[b.id], activa_id)
        vals = list(b.tribunales or [])
        d["tribunales_nombres"] = [TODOS_NOMBRE] if vals == [TODOS] else [nombres.get(v, v) for v in vals]
        items.append(d)
    return {"items": items}


# Registered before ``/demandas/{token}/{demanda_id}`` so these literal segments win.
@router.get("/demandas/{token}/tribunales")
def listar_tribunales(token: str, response: Response, db: Session = Depends(get_db)):
    _no_index(response)
    _validate_token(db, token)
    rows = db.query(TribunalPublico).order_by(TribunalPublico.nombre, TribunalPublico.value).all()
    actualizado = db.query(func.max(TribunalPublico.actualizado_at)).scalar()
    return {"items": [{"value": t.value, "nombre": t.nombre} for t in rows], "actualizado_at": actualizado}


@router.post("/demandas/{token}/busquedas", status_code=201)
def crear_busqueda(token: str, body: BusquedaIn, response: Response, db: Session = Depends(get_db)):
    _no_index(response)
    _validate_token(db, token)
    if body.hasta < body.desde:
        raise _unprocessable("La fecha hasta debe ser igual o posterior a desde.")
    if (body.hasta - body.desde) > timedelta(days=MAX_DIAS - 1):
        raise _unprocessable("El rango máximo es de 1 mes.")
    if body.hasta > _chile_today():
        raise _unprocessable("La fecha hasta no puede ser futura.")
    valores = list(dict.fromkeys(v.strip() for v in body.tribunales if v and v.strip()))
    if not valores:
        raise _unprocessable("Elige al menos un tribunal.")
    catalogo = {v for (v,) in db.query(TribunalPublico.value).all()}
    if valores == [TODOS]:
        total = len(catalogo)
    else:
        for v in valores:
            if v == TODOS or v not in catalogo:
                raise _unprocessable(f"Tribunal no válido: {v}")
        total = len(valores)
    prioridad_tribunales = _prioridad_tribunales(db, body.prioridad_tribunales)
    prioridad_demandantes = _prioridad_demandantes(body.prioridad_demandantes)
    if db.query(BusquedaPublica.id).filter(BusquedaPublica.estado.in_(ESTADOS_ACTIVOS)).first() is not None:
        raise HTTPException(status_code=409, detail=CONFLICT_DETAIL, headers=_HEADERS)
    b = BusquedaPublica(
        desde=body.desde,
        hasta=body.hasta,
        tribunales=valores,
        estado="pendiente",
        tribunales_total=total,
        creada_at=datetime.utcnow(),
        prioridad_tribunales=prioridad_tribunales,
        prioridad_demandantes=prioridad_demandantes,
    )
    db.add(b)
    db.commit()
    db.refresh(b)
    return _busqueda_out(db, b)


BUSQUEDA_NO_ENCONTRADA = "Búsqueda no encontrada."


@router.patch("/demandas/{token}/busquedas/{busqueda_id}/prioridad")
def cambiar_prioridad(
    token: str, busqueda_id: int, body: PrioridadIn, response: Response, db: Session = Depends(get_db)
):
    """S28.3: change the confirmation priorities of a search, also while it runs."""
    _no_index(response)
    _validate_token(db, token)
    b = db.get(BusquedaPublica, busqueda_id)
    if b is None:
        raise HTTPException(status_code=404, detail=BUSQUEDA_NO_ENCONTRADA, headers=_HEADERS)
    campos = body.model_fields_set
    tribunales = _prioridad_tribunales(db, body.prioridad_tribunales or [])
    demandantes = _prioridad_demandantes(body.prioridad_demandantes or [])
    if "prioridad_tribunales" in campos:
        b.prioridad_tribunales = tribunales
    if "prioridad_demandantes" in campos:
        b.prioridad_demandantes = demandantes
    db.commit()
    db.refresh(b)
    return _busqueda_out(db, b)


BUSQUEDA_TERMINADA = "La búsqueda ya está completa: no le quedan causas por confirmar ni PDF por traer."


@router.put("/demandas/{token}/busquedas/{busqueda_id}/activa")
def elegir_busqueda_activa(token: str, busqueda_id: int, response: Response, db: Session = Depends(get_db)):
    """S32.3: choose the search the station works on now (it replaces any earlier choice).

    Unknown id → 404 "Búsqueda no encontrada.". A finished search (listing over and nothing left to
    confirm or, with the S32.6 switch on, to download) → 409 ``BUSQUEDA_TERMINADA``, nothing changed.
    """
    _no_index(response)
    _validate_token(db, token)
    b = db.get(BusquedaPublica, busqueda_id)
    if b is None:
        raise HTTPException(status_code=404, detail=BUSQUEDA_NO_ENCONTRADA, headers=_HEADERS)
    pendientes = _conteos_busquedas(db, [b.id])[b.id]["progreso"]["pendientes"]
    if b.estado not in ESTADOS_ACTIVOS and pendientes == 0:
        raise HTTPException(status_code=409, detail=BUSQUEDA_TERMINADA, headers=_HEADERS)
    db.query(BusquedaPublica).filter(
        BusquedaPublica.id != b.id, BusquedaPublica.activa_elegida_at.isnot(None)
    ).update({BusquedaPublica.activa_elegida_at: None}, synchronize_session=False)
    b.activa_elegida_at = datetime.utcnow()
    db.commit()
    db.refresh(b)
    return _busqueda_out(db, b)


def _busqueda_o_404(db: Session, busqueda_id: int) -> BusquedaPublica:
    b = db.get(BusquedaPublica, busqueda_id)
    if b is None:
        raise HTTPException(status_code=404, detail=BUSQUEDA_NO_ENCONTRADA, headers=_HEADERS)
    return b


@router.post("/demandas/{token}/busquedas/{busqueda_id}/zip", status_code=202)
def pedir_zip(
    token: str, busqueda_id: int, response: Response, tareas: BackgroundTasks, db: Session = Depends(get_db)
):
    """S33.4: build the search's ZIP in the background (API side, never the station). 202 with the
    busqueda object (``zip_estado`` "preparando"); 409 while a build is running; building again
    replaces the old ZIP."""
    _no_index(response)
    _validate_token(db, token)
    _busqueda_o_404(db, busqueda_id)
    if not dz.reservar_zip(db, busqueda_id):
        raise HTTPException(status_code=409, detail=dz.ZIP_EN_PREPARACION, headers=_HEADERS)
    tareas.add_task(dz.construir_zip_en_segundo_plano, sessionmaker(bind=db.get_bind()), busqueda_id)
    b = _busqueda_o_404(db, busqueda_id)
    db.refresh(b)
    return _busqueda_out(db, b)


@router.get("/demandas/{token}/busquedas/{busqueda_id}/zip")
def descargar_zip(token: str, busqueda_id: int, db: Session = Depends(get_db)):
    """S33.4: the ready ZIP, only through the secret link. While preparing or after a failed build →
    409; never asked, or the stored object is gone (90-day rule) → 404, each with a Spanish message."""
    _validate_token(db, token)
    b = _busqueda_o_404(db, busqueda_id)
    if b.zip_estado == dz.ZIP_PREPARANDO:
        raise HTTPException(status_code=409, detail=dz.ZIP_EN_PREPARACION, headers=_HEADERS)
    if b.zip_estado == dz.ZIP_ERROR:
        raise HTTPException(status_code=409, detail=dz.ZIP_FALLIDO, headers=_HEADERS)
    clave = b.zip_storage_key
    if b.zip_estado != dz.ZIP_LISTA or clave != dz.zip_storage_key(b.id):
        raise HTTPException(status_code=404, detail=dz.ZIP_NO_PREPARADO, headers=_HEADERS)
    try:
        flujo = dz.abrir_zip(storage_service.get_storage_backend(), clave)
    except Exception as exc:
        logger.warning("Publico demandas: stored ZIP not available (busqueda %s, %s)", b.id, type(exc).__name__)
        raise HTTPException(status_code=404, detail=dz.ZIP_NO_PREPARADO, headers=_HEADERS) from None

    def _trozos():
        with flujo:
            while trozo := flujo.read(1024 * 1024):
                yield trozo

    headers = {**_PDF_HEADERS, "Content-Disposition": f'attachment; filename="busqueda-{b.id}.zip"'}
    return StreamingResponse(_trozos(), media_type=dz.CONTENT_TYPE, headers=headers)


@router.get("/demandas/{token}/busquedas/actual")
def busqueda_actual(token: str, response: Response, db: Session = Depends(get_db)):
    _no_index(response)
    _validate_token(db, token)
    b = db.query(BusquedaPublica).order_by(BusquedaPublica.id.desc()).first()
    return _busqueda_out(db, b) if b is not None else None


def _del_listado(query, estado_confirmacion: str | None):
    """S33.1/S33.2: every C causa of the search, with or without a lawyer (its PDF is in the ZIP too);
    the screen's ``estado_confirmacion`` filter still narrows it to one state."""
    query = query.filter(busqueda_svc.rol_c_sql())
    if estado_confirmacion == "confirmadas":
        query = query.filter(DemandaPublica.estado_confirmacion == CONFIRMADA)
    elif estado_confirmacion == "por_confirmar":
        query = query.filter(DemandaPublica.estado_confirmacion == POR_CONFIRMAR)
    return query


@router.get("/demandas/{token}/export")
def exportar_demandas(
    token: str,
    response: Response,
    busqueda_id: int = Query(...),
    estado_confirmacion: EstadoConfirmacion | None = Query(None),
    desde: date | None = Query(None),
    hasta: date | None = Query(None),
    q: str | None = Query(None),
    estado: Literal["nuevas", "vistas"] | None = Query(None),
    db: Session = Depends(get_db),
):
    _no_index(response)
    _validate_token(db, token)
    _busqueda_o_404(db, busqueda_id)
    # L31: the Excel downloads exactly what the screen shows (same filters as the list).
    query = _filtrar_pantalla(
        _del_listado(db.query(DemandaPublica), estado_confirmacion)
        .join(BusquedaPublicaDemanda, BusquedaPublicaDemanda.demanda_id == DemandaPublica.id)
        .filter(BusquedaPublicaDemanda.busqueda_id == busqueda_id),
        desde, hasta, q,
    )
    if estado == "nuevas":
        query = query.filter(DemandaPublica.vista_at.is_(None))
    elif estado == "vistas":
        query = query.filter(DemandaPublica.vista_at.isnot(None))
    rows = query.with_entities(
        DemandaPublica.rol, DemandaPublica.fecha_ingreso, DemandaPublica.caratulado, DemandaPublica.tribunal
    ).order_by(DemandaPublica.fecha_ingreso.desc(), DemandaPublica.rol).all()
    # S33.2 (supersedes S31): sheet "Listado", exactly ROL, FECHA, CARATULADO, TRIBUNAL, every cell text.
    return {
        "hoja": de.HOJA_LISTADO,
        "columnas": list(de.COLUMNAS_LISTADO),
        "items": [de.fila_listado(d.rol, d.fecha_ingreso, d.caratulado, d.tribunal) for d in rows],
    }


_PDF_HEADERS = {**_HEADERS, "Referrer-Policy": "no-referrer"}


@router.get("/demandas/{token}/pdf/{demanda_id}")
def abrir_pdf(token: str, demanda_id: int, db: Session = Depends(get_db)):
    """S27.2: the demand PDF stored at search time, inline. No PJUD request is made from here.

    No stored PDF (never read, unreadable, or deleted by the 90-day retention), a bad link or an
    unknown id → 404 "Link no válido.".
    """
    _validate_token(db, token)
    clave = (
        db.query(DemandaPublica.pdf_storage_key)
        .filter(DemandaPublica.id == demanda_id, DemandaPublica.estado_confirmacion != CON_ABOGADO)
        .scalar()
    )
    # Only this demand's own PDF: a tampered key must never reach other objects of the bucket.
    if not clave or clave != storage_service.demanda_publica_pdf_key(demanda_id):
        raise _invalid()
    try:
        data = storage_service.get_storage_backend().retrieve(clave)
    except Exception as exc:
        logger.warning("Publico demandas: stored PDF not available (demanda %s, %s)", demanda_id, type(exc).__name__)
        raise _invalid() from None
    headers = {**_PDF_HEADERS, "Content-Disposition": f'inline; filename="demanda-{demanda_id}.pdf"'}
    return Response(content=data, media_type="application/pdf", headers=headers)


@router.get("/demandas/{token}/{demanda_id}")
def detalle_demanda(token: str, demanda_id: int, response: Response, db: Session = Depends(get_db)):
    _no_index(response)
    _validate_token(db, token)
    d = db.query(DemandaPublica).filter(DemandaPublica.id == demanda_id).first()
    if d is None or d.estado_confirmacion == CON_ABOGADO:
        raise _invalid()
    return {
        "id": d.id,
        "rol": d.rol,
        "tribunal": d.tribunal,
        "caratulado": de.caratula_completa(d.caratulado, d.litigantes),
        "fecha_ingreso": d.fecha_ingreso,
        "encontrada_at": d.encontrada_at,
        "procedimiento": d.procedimiento,
        "materia": d.materia,
        "documento_codigo": d.documento_codigo,
        "partes": de.partes_desde_litigantes(d.litigantes),
        "petitorio": d.petitorio or [],
        "texto_demanda": de.limpiar_texto(d.texto_demanda),
        "vista": d.vista_at is not None,
        "estado_confirmacion": d.estado_confirmacion,
        "pdf_estado": pdf_estado(d),  # S29.4
    }


@router.post("/demandas/{token}/{demanda_id}/pdf/solicitar", status_code=202)
def solicitar_pdf(token: str, demanda_id: int, response: Response, db: Session = Depends(get_db)):
    """S29.2: request the demand PDF; the station reads requested PDFs first (S29.3).

    Sets ``pdf_solicitado_at`` only while no PDF is stored nor marked and no request is pending, so it
    is idempotent and the first request keeps its place in the queue. 202 ``{pdf_estado}``. A bad
    link, an unknown id or a ``con_abogado`` causa → 404 "Link no válido.".
    """
    _no_index(response)
    _validate_token(db, token)
    visible = DemandaPublica.estado_confirmacion != CON_ABOGADO  # no existence leak (as /vista)
    if db.query(DemandaPublica.id).filter(DemandaPublica.id == demanda_id, visible).first() is None:
        raise _invalid()
    nuevo = [
        DemandaPublica.id == demanda_id,
        visible,  # verifier issue 4: never mark a causa that just turned con_abogado
        DemandaPublica.pdf_storage_key.is_(None),
        DemandaPublica.pdf_solicitado_at.is_(None),
    ]
    if db.query(DemandaPublica.id).filter(*nuevo).first() is not None:
        # Verifier issue 1: a bounded number of requests in flight, so a link cannot starve the queue.
        en_camino = (
            db.query(func.count(DemandaPublica.id))
            .filter(DemandaPublica.pdf_solicitado_at.isnot(None), DemandaPublica.pdf_storage_key.is_(None), visible)
            .scalar()
        )
        if en_camino >= settings.PUBLICO_MAX_PDF_PEDIDOS:
            raise HTTPException(
                status_code=429, detail="Hay demasiados PDF pedidos en camino. Prueba más tarde.", headers=_HEADERS
            )
    db.query(DemandaPublica).filter(*nuevo).update(
        {DemandaPublica.pdf_solicitado_at: datetime.utcnow()}, synchronize_session=False
    )
    db.commit()
    d = db.get(DemandaPublica, demanda_id)
    db.refresh(d)
    return {"pdf_estado": pdf_estado(d)}


@router.post("/demandas/{token}/{demanda_id}/vista", status_code=204)
def marcar_vista(token: str, demanda_id: int, db: Session = Depends(get_db)):
    _validate_token(db, token)
    visible = DemandaPublica.estado_confirmacion != CON_ABOGADO  # verifier A4: no existence leak
    if db.query(DemandaPublica.id).filter(DemandaPublica.id == demanda_id, visible).first() is None:
        raise _invalid()
    # First opener wins: only a NULL ``vista_at`` is written.
    db.query(DemandaPublica).filter(DemandaPublica.id == demanda_id, DemandaPublica.vista_at.is_(None)).update(
        {DemandaPublica.vista_at: datetime.utcnow()}, synchronize_session=False
    )
    db.commit()
    return Response(status_code=204, headers=_HEADERS)
