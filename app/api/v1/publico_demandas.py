"""Public, no-auth read of the causas found without demandado lawyer (secret link).

Mounted directly in ``app.main`` (outside ``api_router``/``procurador_gate``).
The token is a path param named ``token`` (redacted by the activity audit) and is never logged.
"""

import hashlib
import hmac
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.api.deps import get_db
from app.models.busqueda_publica import ESTADOS_ACTIVOS, TODOS, BusquedaPublica, BusquedaPublicaDemanda
from app.models.demanda_publica import DemandaPublica
from app.models.public_link_token import PURPOSE_DEMANDAS_PUBLICAS, PublicLinkToken
from app.models.tribunal_publico import TribunalPublico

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
    total = query.count()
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
                "caratulado": d.caratulado,
                "fecha_ingreso": d.fecha_ingreso,
                "encontrada_at": d.encontrada_at,
                "tiene_texto": bool(d.texto_demanda),
                "nueva": creada_at is not None and d.encontrada_at is not None and d.encontrada_at >= creada_at,
            }
            for d in rows
        ],
        "total": total,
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


def _busqueda_out(db: Session, b: BusquedaPublica) -> dict:
    return {
        "id": b.id,
        "desde": b.desde,
        "hasta": b.hasta,
        "tribunales": b.tribunales,
        "estado": b.estado,
        "tribunales_total": b.tribunales_total,
        "tribunales_revisados": b.tribunales_revisados,
        "encontradas": b.encontradas,
        "guardadas": b.guardadas,
        "nuevas": _nuevas(db, b),
        "creada_at": b.creada_at,
        "iniciada_at": b.iniciada_at,
        "terminada_at": b.terminada_at,
    }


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
def exportar_demandas(token: str, response: Response, busqueda_id: int = Query(...), db: Session = Depends(get_db)):
    _no_index(response)
    _validate_token(db, token)
    creada_at = db.query(BusquedaPublica.creada_at).filter(BusquedaPublica.id == busqueda_id).first()
    if creada_at is None:
        raise HTTPException(status_code=404, detail="Búsqueda no encontrada.", headers=_HEADERS)
    creada = creada_at[0]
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
                "caratulado": d.caratulado,
                "nueva": d.encontrada_at is not None and d.encontrada_at >= creada,
                "texto_demanda": d.texto_demanda,
            }
            for d in rows
        ]
    }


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
        "caratulado": d.caratulado,
        "fecha_ingreso": d.fecha_ingreso,
        "encontrada_at": d.encontrada_at,
        "texto_demanda": d.texto_demanda,
    }
