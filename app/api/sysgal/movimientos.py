"""Daily and resumable movement feed for Sysgal."""

import base64
import binascii
import json
from datetime import datetime, time, timedelta, timezone
from typing import List, Literal, Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session

from app.api.deps import get_db
from app.api.sysgal.deps import require_sysgal_key
from app.config import settings
from app.models.case import Case
from app.models.case_litigante import CaseLitigante
from app.models.client import Client
from app.models.document import Document
from app.models.movement import Movement
from app.models.sysgal_causa import SysgalCausa
from app.utils.rut import normalize_rut
from app.services.storage_service import GCSStorageBackend, get_storage_backend


router = APIRouter()
_CHILE_TZ = ZoneInfo("America/Santiago")
_REPRESENTATIVE_PREFIXES = ("AB.", "ABG.", "AP.")
TEXTO_MAX_CHARS = 20_000
TRUNCATION_MARK = "…[truncado]"


class SysgalMovimientoItem(BaseModel):
    movimiento_id: int
    fecha_movimiento: datetime
    encontrado_at: datetime
    etapa: Optional[str] = None
    tramite: Optional[str] = None
    descripcion: str
    folio: Optional[str] = None
    causa_id: int
    rol: str
    caratulado: str
    rut_cliente: Optional[str] = None
    documento_url: Optional[str] = None
    documento_ruta: Optional[str] = None
    sysgal_causa_id: Optional[int] = None
    texto: Optional[str] = None
    resumen: Optional[str] = None
    es_historial: bool = False
    # S11.1: why the item reappears: "gana_causa" | "pierde_causa" | null (served as stored).
    motivo_reemision: Optional[Literal["gana_causa", "pierde_causa"]] = None


class SysgalMovimientosResponse(BaseModel):
    fecha_deteccion: Optional[str] = None
    total: int
    page: int
    per_page: int
    next_cursor: Optional[str] = None
    has_more: bool
    items: List[SysgalMovimientoItem]


class SysgalDocumentoUrlResponse(BaseModel):
    url: str
    expira_en_segundos: int


@router.get("/documentos/url", response_model=SysgalDocumentoUrlResponse)
def obtener_url_documento(
    ruta: str = Query(..., description="Ruta gs:// devuelta en documento_ruta"),
    db: Session = Depends(get_db),
    _key=Depends(require_sysgal_key),
) -> SysgalDocumentoUrlResponse:
    """Create a temporary browser URL for a registered stored document."""
    document = db.query(Document).filter(
        Document.gcs_path == ruta, Document.status == "stored"
    ).first()
    if not document:
        raise HTTPException(status_code=404, detail="Documento no encontrado")

    backend = get_storage_backend(settings)
    prefix = f"gs://{settings.GCS_BUCKET}/"
    if not isinstance(backend, GCSStorageBackend) or not ruta.startswith(prefix):
        raise HTTPException(status_code=400, detail="Ruta de almacenamiento no válida")

    return SysgalDocumentoUrlResponse(
        url=backend.signed_url(ruta[len(prefix):], settings.GCS_SIGNED_URL_TTL),
        expira_en_segundos=settings.GCS_SIGNED_URL_TTL,
    )


def _previous_chilean_day_bounds(
    now: Optional[datetime] = None,
) -> tuple[datetime, datetime, str]:
    """Return UTC-naive bounds for yesterday in America/Santiago.

    Application timestamps are persisted as naive UTC datetimes. Converting
    both Chilean midnights separately also handles DST transition days.
    """
    chile_now = now.astimezone(_CHILE_TZ) if now else datetime.now(_CHILE_TZ)
    target = chile_now.date() - timedelta(days=1)
    start_local = datetime.combine(target, time.min, tzinfo=_CHILE_TZ)
    end_local = datetime.combine(target + timedelta(days=1), time.min, tzinfo=_CHILE_TZ)
    start_utc = start_local.astimezone(timezone.utc).replace(tzinfo=None)
    end_utc = end_local.astimezone(timezone.utc).replace(tzinfo=None)
    return start_utc, end_utc, target.isoformat()


def _encode_cursor(created_at: datetime, movement_id: int) -> str:
    """Encode an exclusive ``(created_at, id)`` position as URL-safe text."""
    timestamp = created_at.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
    raw = json.dumps([timestamp, movement_id], separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[datetime, int]:
    """Decode and validate a cursor produced by :func:`_encode_cursor`."""
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        timestamp, movement_id = json.loads(
            base64.urlsafe_b64decode(padded.encode()).decode()
        )
        parsed = datetime.fromisoformat(str(timestamp).replace("Z", "+00:00"))
        if (
            parsed.tzinfo is None
            or isinstance(movement_id, bool)
            or not isinstance(movement_id, int)
        ):
            raise ValueError
        if movement_id < 0:
            raise ValueError
        return parsed.astimezone(timezone.utc).replace(tzinfo=None), movement_id
    except (
        ValueError,
        TypeError,
        json.JSONDecodeError,
        UnicodeDecodeError,
        binascii.Error,
    ) as exc:
        raise HTTPException(status_code=422, detail="Cursor 'desde' inválido") from exc


def _client_ruts_by_case(db: Session, case_ids: list[int]) -> dict[int, str]:
    """Resolve one best client RUT per case without an N+1 query.

    ``Case.client`` is authoritative when populated. Legacy cases commonly do
    not have it, so fall back to a non-representative litigant. Natural-person
    demandados are preferred, matching the existing portfolio convention.
    """
    if not case_ids:
        return {}

    result = {
        case_id: normalize_rut(rut)
        for case_id, rut in (
            db.query(Case.id, Client.rut)
            .join(Client, Client.id == Case.client_id)
            .filter(Case.id.in_(case_ids), Client.rut.isnot(None), Client.rut != "")
            .all()
        )
    }

    rows = (
        db.query(
            CaseLitigante.case_id,
            CaseLitigante.rut,
            CaseLitigante.participante,
            CaseLitigante.persona_type,
        )
        .filter(
            CaseLitigante.case_id.in_(case_ids),
            CaseLitigante.rut.isnot(None),
            CaseLitigante.rut != "",
        )
        .order_by(CaseLitigante.case_id, CaseLitigante.id)
        .all()
    )

    candidates: dict[int, list[tuple[int, str]]] = {}
    for case_id, rut, role, person_type in rows:
        upper_role = (role or "").upper()
        if upper_role.startswith(_REPRESENTATIVE_PREFIXES):
            continue
        priority = (
            0
            if upper_role.startswith("DDO") and person_type != "JURIDICA"
            else 1
        )
        candidates.setdefault(case_id, []).append((priority, rut))

    for case_id, values in candidates.items():
        if case_id not in result:
            result[case_id] = normalize_rut(min(values, key=lambda item: item[0])[1])
    return result


def _sysgal_causa_ids_by_case(db: Session, case_ids: list[int]) -> dict[int, int]:
    """Sysgal ``causa.id`` linked to each case, in one query.

    Causas deleted in Sysgal are not a link. When several live causas point at
    the same case, the lowest ``sysgal_id`` wins so the answer is stable.

    Sysgal links ONE ``Case`` per causa, but a causa can have several cuadernos
    (same ROL and court, another ``Case`` row). An unlinked case takes the causa
    of its linked siblings when they all point at the same one AND the case's client
    RUT equals that Sysgal causa's own ``rut_cliente`` (Sysgal rejected C-1325-2022,
    whose CASE cuadernos share a RUT that differs from Sysgal's, 17/12); otherwise
    null (no guessing). A few extra queries per page, only when unlinked cases exist.
    """
    if not case_ids:
        return {}
    result: dict[int, int] = {}
    for sysgal_id, case_id in (
        db.query(SysgalCausa.sysgal_id, SysgalCausa.case_id)
        .filter(SysgalCausa.case_id.in_(case_ids), SysgalCausa.eliminada.is_(False))
        .order_by(SysgalCausa.case_id, SysgalCausa.sysgal_id)
        .all()
    ):
        result.setdefault(case_id, sysgal_id)

    sin_vinculo = [cid for cid in case_ids if cid not in result]
    if not sin_vinculo:
        return result
    identidad = {
        cid: (rol, court_id)
        for cid, rol, court_id in db.query(Case.id, Case.rol, Case.court_id).filter(Case.id.in_(sin_vinculo))
    }
    roles = {rol for rol, _court in identidad.values()}
    causas_por_identidad: dict[tuple, dict[int, Optional[str]]] = {}
    for rol, court_id, sysgal_id, rut_sysgal in (
        db.query(Case.rol, Case.court_id, SysgalCausa.sysgal_id, SysgalCausa.rut_cliente)
        .join(SysgalCausa, SysgalCausa.case_id == Case.id)
        .filter(Case.rol.in_(roles), SysgalCausa.eliminada.is_(False))
    ):
        rut = normalize_rut(rut_sysgal) if rut_sysgal else None
        causas_por_identidad.setdefault((rol, court_id), {})[sysgal_id] = rut
    if not causas_por_identidad:
        return result
    ruts = _client_ruts_by_case(db, sin_vinculo)
    for cid, ident in identidad.items():
        causas = causas_por_identidad.get(ident, {})
        rut_propio = ruts.get(cid)
        if len(causas) == 1 and rut_propio:
            sysgal_id, rut_sysgal = next(iter(causas.items()))
            if rut_sysgal == rut_propio:
                result[cid] = sysgal_id
    return result


def _movement_text(documents: list[Document]) -> Optional[str]:
    """Join the stored documents' text, capped at 20,000 chars with the mark.

    The cap includes the mark. ``None`` when no stored document has text.
    """
    parts = [
        document.texto
        for document in documents
        if document.status == "stored" and document.texto and document.texto.strip()
    ]
    if not parts:
        return None
    text = "\n\n".join(parts)
    if len(text) <= TEXTO_MAX_CHARS:
        return text
    return text[: TEXTO_MAX_CHARS - len(TRUNCATION_MARK)] + TRUNCATION_MARK


@router.get("/movimientos", response_model=SysgalMovimientosResponse)
def list_previous_day_movements(
    desde: Optional[str] = Query(
        None,
        description="Cursor entregado como next_cursor por una respuesta anterior",
    ),
    cursor: Optional[Literal["actualizado"]] = Query(
        None,
        description=(
            "Opcional. 'actualizado' ordena por (coalesce(actualizado_at, created_at), id): "
            "un movimiento reaparece una vez cuando llega su texto. Excluye el historial "
            "de una causa (es_historial). Requiere 'desde'."
        ),
    ),
    page: int = Query(1, ge=1, description="Página solicitada"),
    per_page: int = Query(
        100,
        ge=1,
        le=1000,
        description="Cantidad máxima de movimientos por página",
    ),
    db: Session = Depends(get_db),
    _key=Depends(require_sysgal_key),
) -> SysgalMovimientosResponse:
    """List newly detected movements, either for yesterday or after a cursor.

    Without ``desde``, returns the closed Chilean calendar day of yesterday in
    descending order. With ``desde``, returns every movement after that
    exclusive ``(created_at, id)`` position in ascending order, allowing a
    consumer that was offline for several days to resume without gaps.

    With ``cursor=actualizado`` the position is
    ``(coalesce(actualizado_at, created_at), id)`` instead, so a movement whose
    text arrives after it was served appears once more. That mode also
    excludes ``es_historial`` rows (a case's history, S8.2) in SQL, so the
    count and the cursor only see new movements. Clients that do not send
    ``cursor`` keep the ``(created_at, id)`` contract unchanged.
    """
    base_query = db.query(Movement, Case).join(Case, Case.id == Movement.case_id)
    target = None
    by_update = cursor == "actualizado"
    position = func.coalesce(Movement.actualizado_at, Movement.created_at)
    if by_update:
        if not desde:
            raise HTTPException(
                status_code=422, detail="cursor=actualizado requiere 'desde'"
            )
        cursor_at, cursor_id = _decode_cursor(desde)
        base_query = base_query.filter(
            Movement.es_historial.is_(False),
            or_(
                position > cursor_at,
                and_(position == cursor_at, Movement.id > cursor_id),
            ),
        )
        ordering = (position.asc(), Movement.id.asc())
    elif desde:
        cursor_at, cursor_id = _decode_cursor(desde)
        base_query = base_query.filter(
            or_(
                Movement.created_at > cursor_at,
                and_(Movement.created_at == cursor_at, Movement.id > cursor_id),
            )
        )
        ordering = (Movement.created_at.asc(), Movement.id.asc())
    else:
        start_utc, end_utc, target = _previous_chilean_day_bounds()
        base_query = base_query.filter(
            Movement.created_at >= start_utc, Movement.created_at < end_utc
        )
        ordering = (Movement.created_at.desc(), Movement.id.desc())

    total = base_query.count()
    rows = (
        base_query
        .order_by(*ordering)
        .offset((page - 1) * per_page)
        .limit(per_page)
        .all()
    )

    movement_ids = [movement.id for movement, _case in rows]
    case_ids = list({case.id for _movement, case in rows})
    client_ruts = _client_ruts_by_case(db, case_ids)
    sysgal_causa_ids = _sysgal_causa_ids_by_case(db, case_ids)

    documents_by_movement: dict[int, list[Document]] = {}
    if movement_ids:
        for document in (
            db.query(Document)
            .filter(Document.movement_id.in_(movement_ids))
            .order_by(Document.movement_id, Document.id)
            .all()
        ):
            documents_by_movement.setdefault(document.movement_id, []).append(document)

    items = []
    for movement, case in rows:
        movement_documents = documents_by_movement.get(movement.id, [])
        document = movement_documents[0] if movement_documents else None
        items.append(
            SysgalMovimientoItem(
                movimiento_id=movement.id,
                fecha_movimiento=movement.movement_date,
                encontrado_at=movement.created_at,
                etapa=movement.stage,
                tramite=movement.procedure,
                descripcion=movement.description,
                folio=movement.folio,
                causa_id=case.id,
                rol=case.rol,
                caratulado=f"{case.plaintiff or ''}/{case.defendant or ''}",
                rut_cliente=client_ruts.get(case.id),
                documento_url=(
                    movement.document_url
                    or (document.pjud_url if document is not None else None)
                ),
                documento_ruta=document.gcs_path if document is not None else None,
                sysgal_causa_id=sysgal_causa_ids.get(case.id),
                texto=_movement_text(movement_documents),
                resumen=movement.resumen,
                es_historial=bool(movement.es_historial),
                motivo_reemision=movement.motivo_reemision,
            )
        )

    has_more = page * per_page < total
    next_cursor = None
    if by_update and items:
        last_movement = rows[-1][0]
        next_cursor = _encode_cursor(
            last_movement.actualizado_at or last_movement.created_at, last_movement.id
        )
    elif desde and items:
        last_movement = rows[-1][0]
        next_cursor = _encode_cursor(last_movement.created_at, last_movement.id)
    elif not desde and items and not has_more:
        # Bootstrap resumable consumption only after the caller reaches the
        # final daily page. The mark is the newest row in the whole closed
        # window, not the oldest row that happens to be on the final page.
        newest = (
            base_query.order_by(Movement.created_at.desc(), Movement.id.desc())
            .limit(1)
            .first()
        )
        if newest:
            next_cursor = _encode_cursor(newest[0].created_at, newest[0].id)

    return SysgalMovimientosResponse(
        fecha_deteccion=target,
        total=total,
        page=page,
        per_page=per_page,
        next_cursor=next_cursor,
        has_more=has_more,
        items=items,
    )
