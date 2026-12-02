"""Public, no-auth read of the causas found without demandado lawyer (secret link).

Mounted directly in ``app.main`` (outside ``api_router``/``procurador_gate``).
The token is a path param named ``token`` (redacted by the activity audit) and is never logged.
"""

import hashlib
import hmac
from html import escape
from datetime import date, datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.api.deps import get_db
from app.config import settings
from app.models.busqueda_publica import ESTADOS_ACTIVOS, TODOS, BusquedaPublica, BusquedaPublicaDemanda
from app.models.demanda_publica import DemandaPublica
from app.models.public_link_token import PURPOSE_DEMANDAS_PUBLICAS, PublicLinkToken
from app.models.tribunal_publico import TribunalPublico
from app.scrapper.pjud.publico_fecha import PUBLICO_DOCU_URL
from app.services import app_settings
from app.services import demanda_estructura as de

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


@router.get("/demandas/{token}")
def listar_demandas(
    token: str,
    response: Response,
    desde: date | None = Query(None),
    hasta: date | None = Query(None),
    q: str | None = Query(None),
    busqueda_id: int | None = Query(None),
    estado: Literal["nuevas", "vistas"] | None = Query(None),
    page: int = Query(1, ge=1),
    per_page: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db),
):
    _no_index(response)
    _validate_token(db, token)
    query = db.query(DemandaPublica)
    if busqueda_id is not None:
        query = query.filter(
            DemandaPublica.id.in_(
                db.query(BusquedaPublicaDemanda.demanda_id).filter(BusquedaPublicaDemanda.busqueda_id == busqueda_id)
            )
        )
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


class BusquedaIn(BaseModel):
    desde: date
    hasta: date
    tribunales: list[str]


def _unprocessable(detail: str) -> HTTPException:
    return HTTPException(status_code=422, detail=detail, headers=_HEADERS)


def _nuevas(db: Session, b: BusquedaPublica) -> int:
    """Demandas linked to the search that it stored itself (same rule as the item ``nueva``)."""
    return (
        db.query(func.count(DemandaPublica.id))
        .join(BusquedaPublicaDemanda, BusquedaPublicaDemanda.demanda_id == DemandaPublica.id)
        .filter(BusquedaPublicaDemanda.busqueda_id == b.id, DemandaPublica.encontrada_at >= b.creada_at)
        .scalar()
        or 0
    )


def _sin_revisar(db: Session, b: BusquedaPublica) -> int:
    """Linked demandas nobody has opened yet."""
    return (
        db.query(func.count(DemandaPublica.id))
        .join(BusquedaPublicaDemanda, BusquedaPublicaDemanda.demanda_id == DemandaPublica.id)
        .filter(BusquedaPublicaDemanda.busqueda_id == b.id, DemandaPublica.vista_at.is_(None))
        .scalar()
        or 0
    )


def _busqueda_dict(b: BusquedaPublica, nuevas: int, sin_revisar: int) -> dict:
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
        "nuevas": nuevas,
        "sin_revisar": sin_revisar,
        "creada_at": b.creada_at,
        "iniciada_at": b.iniciada_at,
        "pausa_hasta": b.pausa_hasta,
        "terminada_at": b.terminada_at,
    }


def _busqueda_out(db: Session, b: BusquedaPublica) -> dict:
    return _busqueda_dict(b, _nuevas(db, b), _sin_revisar(db, b))


TODOS_NOMBRE = "Todos los tribunales"


@router.get("/demandas/{token}/busquedas")
def listar_busquedas(token: str, response: Response, db: Session = Depends(get_db)):
    _no_index(response)
    _validate_token(db, token)
    busquedas = db.query(BusquedaPublica).order_by(BusquedaPublica.creada_at.desc(), BusquedaPublica.id.desc()).all()
    if not busquedas:
        return {"items": []}
    # Grouped queries, independent of the number of searches.
    nuevas: dict[int, int] = {}
    sin_revisar: dict[int, int] = {}
    for bid, creada, vista, encontrada in (
        db.query(
            BusquedaPublicaDemanda.busqueda_id,
            BusquedaPublica.creada_at,
            DemandaPublica.vista_at,
            DemandaPublica.encontrada_at,
        )
        .join(BusquedaPublica, BusquedaPublica.id == BusquedaPublicaDemanda.busqueda_id)
        .join(DemandaPublica, DemandaPublica.id == BusquedaPublicaDemanda.demanda_id)
        .all()
    ):
        if vista is None:
            sin_revisar[bid] = sin_revisar.get(bid, 0) + 1
        if encontrada is not None and creada is not None and encontrada >= creada:
            nuevas[bid] = nuevas.get(bid, 0) + 1
    valores = {v for b in busquedas for v in (b.tribunales or []) if v != TODOS}
    nombres = (
        dict(db.query(TribunalPublico.value, TribunalPublico.nombre).filter(TribunalPublico.value.in_(valores)).all())
        if valores
        else {}
    )
    items = []
    for b in busquedas:
        d = _busqueda_dict(b, nuevas.get(b.id, 0), sin_revisar.get(b.id, 0))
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
    if db.query(BusquedaPublica.id).filter(BusquedaPublica.estado.in_(ESTADOS_ACTIVOS)).first() is not None:
        raise HTTPException(status_code=409, detail=CONFLICT_DETAIL, headers=_HEADERS)
    b = BusquedaPublica(
        desde=body.desde,
        hasta=body.hasta,
        tribunales=valores,
        estado="pendiente",
        tribunales_total=total,
        creada_at=datetime.utcnow(),
    )
    db.add(b)
    db.commit()
    db.refresh(b)
    return _busqueda_out(db, b)


@router.get("/demandas/{token}/busquedas/actual")
def busqueda_actual(token: str, response: Response, db: Session = Depends(get_db)):
    _no_index(response)
    _validate_token(db, token)
    b = db.query(BusquedaPublica).order_by(BusquedaPublica.id.desc()).first()
    return _busqueda_out(db, b) if b is not None else None


@router.get("/demandas/{token}/export")
def exportar_demandas(
    token: str, request: Request, response: Response, busqueda_id: int = Query(...), db: Session = Depends(get_db)
):
    _no_index(response)
    _validate_token(db, token)
    creada_at = db.query(BusquedaPublica.creada_at).filter(BusquedaPublica.id == busqueda_id).first()
    if creada_at is None:
        raise HTTPException(status_code=404, detail="Búsqueda no encontrada.", headers=_HEADERS)
    creada = creada_at[0]
    con_rut = app_settings.get_int(db, app_settings.KEY_DEMANDAS_RUT_EN_EXCEL, 0) == 1
    base = (settings.PUBLICO_API_BASE_URL or str(request.base_url)).rstrip("/")
    rows = (
        db.query(DemandaPublica)
        .join(BusquedaPublicaDemanda, BusquedaPublicaDemanda.demanda_id == DemandaPublica.id)
        .filter(BusquedaPublicaDemanda.busqueda_id == busqueda_id)
        .order_by(DemandaPublica.fecha_ingreso.desc(), DemandaPublica.rol)
        .all()
    )
    return {
        "items": [
            {
                "fecha_ingreso": d.fecha_ingreso,
                "rol": d.rol,
                "tribunal": d.tribunal,
                "caratulado": de.caratula_completa(d.caratulado, d.litigantes),
                "nueva": d.encontrada_at is not None and d.encontrada_at >= creada,
                "texto_demanda": d.texto_demanda,
                **de.partes_para_excel(d.litigantes, d.partes_rut, con_rut=con_rut),
                "url_pdf": f"{base}/api/v1/publico/demandas/{token}/pdf/{d.id}" if d.pjud_doc_token else None,
                "monto": d.monto,
            }
            for d in rows
        ]
    }


_PDF_HEADERS = {**_HEADERS, "Referrer-Policy": "no-referrer"}


@router.get("/demandas/{token}/pdf/{demanda_id}", response_class=HTMLResponse)
def abrir_pdf(token: str, demanda_id: int, db: Session = Depends(get_db)):
    """S24.2: tiny page that POSTs the stored PJUD token to docu.php from the user's own browser.

    Our server makes no PJUD request and never keeps the PDF.
    """
    _validate_token(db, token)
    valor = db.query(DemandaPublica.pjud_doc_token).filter(DemandaPublica.id == demanda_id).scalar()
    if not valor:
        raise _invalid()
    page = (
        '<!doctype html><html lang="es"><head><meta charset="utf-8">'
        '<meta name="robots" content="noindex, nofollow"><meta name="referrer" content="no-referrer">'
        "<title>Abriendo demanda…</title></head><body>"
        f'<form id="f" method="post" action="{escape(PUBLICO_DOCU_URL)}">'
        f'<input type="hidden" name="valorEncTxtDmda" value="{escape(valor, quote=True)}">'
        '<noscript><button type="submit">Abrir demanda en el Poder Judicial</button></noscript></form>'
        '<script>document.getElementById("f").submit();</script></body></html>'
    )
    return HTMLResponse(page, headers=_PDF_HEADERS)


@router.get("/demandas/{token}/{demanda_id}")
def detalle_demanda(token: str, demanda_id: int, response: Response, db: Session = Depends(get_db)):
    _no_index(response)
    _validate_token(db, token)
    d = db.query(DemandaPublica).filter(DemandaPublica.id == demanda_id).first()
    if d is None:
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
    }


@router.post("/demandas/{token}/{demanda_id}/vista", status_code=204)
def marcar_vista(token: str, demanda_id: int, db: Session = Depends(get_db)):
    _validate_token(db, token)
    if db.query(DemandaPublica.id).filter(DemandaPublica.id == demanda_id).first() is None:
        raise _invalid()
    # First opener wins: only a NULL ``vista_at`` is written.
    db.query(DemandaPublica).filter(DemandaPublica.id == demanda_id, DemandaPublica.vista_at.is_(None)).update(
        {DemandaPublica.vista_at: datetime.utcnow()}, synchronize_session=False
    )
    db.commit()
    return Response(status_code=204, headers=_HEADERS)
