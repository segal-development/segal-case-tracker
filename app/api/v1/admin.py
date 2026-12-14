"""Admin-only operational endpoints (mounted at /api/v1/admin)."""

import secrets
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.api.deps import get_db, require_admin
from app.models.lawyer import Lawyer
from app.models.pjud_request_count import PjudRequestCount
from app.models.public_link_token import PURPOSE_DEMANDAS_PUBLICAS, PublicLinkToken
from app.services import app_settings, estacion_reinicio, reconciliacion_tribunal
from app.services.egress_guard import parse_entry
from app.services.pjud_metrics import KIND_REQUEST

router = APIRouter()


class ReinicioSolicitado(BaseModel):
    solicitado_at: int
    pendiente: bool


class ReinicioEstado(BaseModel):
    solicitado_at: int | None = None
    hecho_at: int | None = None
    pendiente: bool


@router.post("/estacion/reinicio", response_model=ReinicioSolicitado)
def solicitar_reinicio(_: str = Depends(require_admin), db: Session = Depends(get_db)):
    """Ask the scraping station to soft-reset; idempotent while a request is pending."""
    est = estacion_reinicio.solicitar(db, datetime.now(UTC))
    db.commit()
    return {"solicitado_at": est["solicitado_at"], "pendiente": est["pendiente"]}


@router.get("/estacion/reinicio", response_model=ReinicioEstado)
def estado_reinicio(_: str = Depends(require_admin), db: Session = Depends(get_db)):
    return estacion_reinicio.estado(db)


class IpsPermitidas(BaseModel):
    ips: list[str]


def _read_ips(db: Session) -> list[str]:
    raw = app_settings.get_text(db, app_settings.KEY_IPS_PERMITIDAS, "") or ""
    return [p.strip() for p in raw.split(",") if p.strip()]


@router.get("/estacion/ips-permitidas", response_model=IpsPermitidas)
def get_ips_permitidas(_: str = Depends(require_admin), db: Session = Depends(get_db)):
    """Egress allow-list the station reads (DB value; empty = allow-list off unless env sets one)."""
    return {"ips": _read_ips(db)}


@router.put("/estacion/ips-permitidas", response_model=IpsPermitidas)
def put_ips_permitidas(
    body: IpsPermitidas, _: str = Depends(require_admin), db: Session = Depends(get_db)
):
    """Replace the allow-list. Every entry must be an IP or CIDR; otherwise 422 and nothing is saved."""
    entries: list[str] = []
    for entry in body.ips:
        entry = entry.strip()
        net = None if "," in entry else parse_entry(entry, strict=True)
        if net is None or net.prefixlen == 0:
            raise HTTPException(status_code=422, detail=f"Entrada inválida (IP o CIDR esperado): {entry!r}")
        if entry not in entries:
            entries.append(entry)
    app_settings.set_text(db, app_settings.KEY_IPS_PERMITIDAS, ",".join(entries))
    db.commit()
    return {"ips": entries}


@router.get("/pjud/actividad")
def pjud_actividad(
    days: int = Query(7, ge=1, le=90),
    _: str = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """PJUD footprint of the station: requests and rejections over the last *days*.

    Admin only because it carries egress IPs. Counts come from ``pjud_request_counts``.
    """
    since = datetime.now(UTC).replace(tzinfo=None, minute=0, second=0, microsecond=0) - timedelta(days=days)
    rows = (
        db.query(PjudRequestCount)
        .filter(PjudRequestCount.hour_utc >= since)
        .order_by(PjudRequestCount.hour_utc)
        .all()
    )
    names = {i: n for i, n in db.query(Lawyer.id, Lawyer.name).all()}

    def bump(bucket: dict, key, row) -> None:
        entry = bucket.setdefault(key, {"requests": 0, "rejections": 0})
        entry["requests" if row.kind == KIND_REQUEST else "rejections"] += row.count

    per_day: dict = {}
    per_hour: dict = {}
    by_ip: dict = {}
    by_action: dict = {}
    by_account: dict = {}
    rejections: dict = {}
    for r in rows:
        bump(per_day, r.hour_utc.date().isoformat(), r)
        bump(per_hour, r.hour_utc.isoformat(), r)
        bump(by_ip, r.egress_ip, r)
        bump(by_action, r.action, r)
        bump(by_account, r.lawyer_id, r)
        if r.kind != KIND_REQUEST:
            k = (r.kind, r.egress_ip, r.action, r.lawyer_id)
            rejections[k] = rejections.get(k, 0) + r.count

    return {
        "days": days,
        "total_requests": sum(v["requests"] for v in per_day.values()),
        "total_rejections": sum(v["rejections"] for v in per_day.values()),
        "per_day": [{"day": k, **v} for k, v in sorted(per_day.items())],
        "per_hour": [{"hour_utc": k, **v} for k, v in sorted(per_hour.items())],
        "by_ip": [{"egress_ip": k, **v} for k, v in sorted(by_ip.items())],
        "by_action": [{"action": k, **v} for k, v in sorted(by_action.items())],
        "by_account": [
            {"lawyer_id": k, "name": names.get(k), **v}
            for k, v in sorted(by_account.items(), key=lambda kv: (kv[0] is None, kv[0] or 0))
        ],
        "rejections": [
            {"kind": k[0], "egress_ip": k[1], "action": k[2], "lawyer_id": k[3], "count": c}
            for k, c in sorted(rejections.items(), key=lambda kv: (kv[0][0], kv[0][1], kv[0][2], kv[0][3] or 0))
        ],
    }


# --- Secret link for the public "causas sin abogado" page ---------------------------------

def _active_demandas_link(db: Session):
    return (
        db.query(PublicLinkToken)
        .filter(PublicLinkToken.purpose == PURPOSE_DEMANDAS_PUBLICAS, PublicLinkToken.revoked_at.is_(None))
        .order_by(PublicLinkToken.id.desc())
        .all()
    )


@router.get("/demandas-publicas/link")
def estado_link_demandas(_: str = Depends(require_admin), db: Session = Depends(get_db)):
    """Whether a link is active. Never returns the token (only its hash is stored)."""
    active = _active_demandas_link(db)
    if not active:
        return {"activo": False, "creado_at": None, "last_used_at": None}
    row = active[0]
    return {"activo": True, "creado_at": row.created_at, "last_used_at": row.last_used_at}


@router.post("/demandas-publicas/link")
def rotar_link_demandas(rut: str = Depends(require_admin), db: Session = Depends(get_db)):
    """Create a new link and revoke the previous one. The token is shown only here."""
    from app.api.v1.publico_demandas import hash_token

    now = datetime.utcnow()
    for old in _active_demandas_link(db):
        old.revoked_at = now
    lawyer = db.query(Lawyer).filter(Lawyer.rut == rut).first()
    token = secrets.token_urlsafe(32)
    db.add(
        PublicLinkToken(
            purpose=PURPOSE_DEMANDAS_PUBLICAS,
            token_hash=hash_token(token),
            created_at=now,
            created_by=lawyer.id if lawyer else None,
        )
    )
    db.commit()
    return {"token": token}


class ModoReconciliacion(BaseModel):
    modo: str


@router.get("/reconciliacion-tribunal")
def estado_reconciliacion(_: str = Depends(require_admin), db: Session = Depends(get_db)):
    """Switch ``reconciliar_por_tribunal`` (S5.2) and the per-mode totals; braked cases listed apart."""
    return reconciliacion_tribunal.resumen(db)


@router.put("/reconciliacion-tribunal", response_model=ModoReconciliacion)
def put_modo_reconciliacion(
    body: ModoReconciliacion, _: str = Depends(require_admin), db: Session = Depends(get_db)
):
    """``dry_run`` (count only) or ``on`` (remove with backup). Anything else: 422, nothing saved."""
    try:
        reconciliacion_tribunal.set_modo(db, body.modo)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    db.commit()
    return {"modo": body.modo}


@router.post("/reconciliacion-tribunal/priorizar-incorporadas")
def priorizar_incorporadas(_: str = Depends(require_admin), db: Session = Depends(get_db)):
    """S5.3, one shot: cases incorporated from Sysgal go first in the detail rotation."""
    result = reconciliacion_tribunal.priorizar_incorporadas(db)
    db.commit()
    return result


@router.delete("/demandas-publicas/link", status_code=204)
def revocar_link_demandas(_: str = Depends(require_admin), db: Session = Depends(get_db)):
    now = datetime.utcnow()
    for old in _active_demandas_link(db):
        old.revoked_at = now
    db.commit()
    return Response(status_code=204)
