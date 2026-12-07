"""Cases endpoints - Read from database."""

import io
from dataclasses import asdict
import logging
import re
from typing import List, Literal, Optional
from fastapi import APIRouter, Depends, HTTPException, status, Query
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session, joinedload
from sqlalchemy import and_, nullslast, or_, func, not_, select

from app.api.deps import (
    get_db,
    get_current_lawyer,
    require_auditor,
    _resolve_lawyer_id,
    resolve_case_scope,
    apply_case_scope,
    ALL_CASES,
)
from app.models.alert import Alert
from app.models.case import EFFECTIVE_LAWYER_ID, Case
from app.models.case_deadline import CaseDeadline
from app.models.lawyer import Lawyer
from app.models.case_litigante import CaseLitigante
from app.models.case_notificacion import CaseNotificacion
from app.models.case_escrito import CaseEscrito
from app.models.case_exhorto import CaseExhorto
from app.models.movement import Movement
from app.models.court import Court
from app.models.liberacion import LIB_APLICADO, LiberacionRequest
from app.models.sync_history import SyncHistory
from app.models.sysgal_causa import SysgalCausa
from app.models.document import Document
from app.models.generated_document import GeneratedDocument
from app.services.causa_activa import (
    CASE_ACTIVA_FILTER,
    Excluidas,
    activa_fields,
    excluidas_query,
)
from app.services.contrato_estado import ddo_info_by_case
from app.api.v1.deadlines import EstadoPagoResponse
from app.api.v1.priority_cases import (
    movimiento_nuevo_case_ids,
    own_lawyer_id,
    priority_case_ids,
    unread_movement_alert_clause,
)
from app.services.sysgal_cobertura import COBERTURAS
from app.services.sysgal_cuotas import estado_pago_por_case
from app.services.timeline_service import build_case_timeline
from app.services.case_diagnostico import classify, days_since
from app.services.deadline_engine import is_medida_prejudicial
from app.services.poder_deadline import (
    is_excepciones_filing,
    parse_extended_from,
    window_resolutions,
)
from app.services.procedural_classifier import MovementClassifier
from app.utils.rut import clean_rut

logger = logging.getLogger(__name__)

router = APIRouter()


# ============================================================================
# RESPONSE SCHEMAS (inline for clarity)
# ============================================================================

from pydantic import BaseModel
from datetime import date, datetime


class CourtInfo(BaseModel):
    id: int
    name: str
    region: Optional[str] = None

    class Config:
        from_attributes = True


class CaseResponse(BaseModel):
    """Case from database."""
    id: int
    rol: str
    competencia: str
    court: Optional[CourtInfo] = None
    plaintiff: Optional[str] = None
    defendant: Optional[str] = None
    procedure: Optional[str] = None
    status: str
    filed_at: Optional[datetime] = None
    last_movement_at: Optional[datetime] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    # Procedural deadline engine fields (populated by DeadlineEngine.recompute_case)
    procedural_state: Optional[str] = None
    semaforo: Optional[str] = None
    # Why the engine forced the semáforo (abandono / plazo fatal vencido); None otherwise.
    semaforo_motivo: Optional[str] = None
    next_deadline_at: Optional[date] = None
    abandono_disponible: bool = False
    next_deadline_fatal: bool = False
    en_apremio: bool = False
    esperando_tribunal: bool = False
    # Prescripción advisory
    titulo_tipo: Optional[str] = None
    titulo_fecha: Optional[date] = None
    prescripcion_cumplida: bool = False
    # Compliance axis: a FATAL plazo of the firm was lost (see DeadlineEngine).
    plazo_fatal_incumplido: bool = False
    # Incorporated from Sysgal while the patrocinio is not accredited in PJUD yet.
    patrocinio_pendiente: bool = False
    # Sysgal knows the causa and considers it ended (not counted in the matriz figures).
    terminada_en_sysgal: bool = False
    # Contract state of the client (activo/moroso/caducado/sin_dato; None = not computed yet) and the single
    # "causa activa" flag every total uses (see app.services.causa_activa).
    contrato_estado: Optional[str] = None
    es_activa: bool = True
    prescripcion_fecha: Optional[date] = None
    # Sysgal cobertura (derived from the demandado's cached commercial state).
    # Populated ONLY for cases in abandono/apremio/prescripción that have a
    # DDO litigante with a RUT; None otherwise. See _sysgal_info_by_case.
    sysgal_cobertura: Optional[str] = None
    sysgal_estado_codigo: Optional[str] = None
    sysgal_vigencia_hasta: Optional[date] = None
    sysgal_synced_at: Optional[datetime] = None
    # A linked (non-eliminada) Sysgal causa is blocked, e.g. for client morosity (S9). The causa is NOT
    # finished: the case stays activa; the card/list show "Bloqueada por morosidad" / "Bloqueada en Sysgal".
    sysgal_bloqueada: bool = False
    sysgal_motivo_bloqueo: Optional[str] = None
    # Matriz de clasificación (M1 Baja/M1 Alta/M2/M3) — populated by
    # app.services.matriz_classifier.classify_case. See app/api/v1/matriz.py.
    matriz: Optional[str] = None
    matriz_etapa: Optional[str] = None
    matriz_origen: Optional[str] = None
    # Asignación por nivel (override of who works this causa internally).
    # None means "not reassigned" — see Case.effective_lawyer_id.
    assigned_lawyer_id: Optional[int] = None
    assigned_lawyer_nombre: Optional[str] = None
    asignado: bool = False
    # The lawyer who works this causa (Case.effective_lawyer_id: the override
    # when set, else the provenance lawyer). Same names as the Plazos panel.
    # Optional so an unknown lawyer never breaks the payload.
    abogado_id: Optional[int] = None
    abogado_nombre: Optional[str] = None
    # Marked as priority by the CURRENT lawyer (personal; see app.api.v1.priority_cases).
    is_priority: bool = False
    # The CURRENT lawyer has an unread movement alert (Novedades) on this causa.
    movimiento_nuevo: bool = False

    class Config:
        from_attributes = True


class MovementResponse(BaseModel):
    """Movement from database."""
    id: int
    folio: Optional[str] = None
    stage: Optional[str] = None
    procedure: Optional[str] = None
    description: str
    movement_date: datetime
    created_at: Optional[datetime] = None

    class Config:
        from_attributes = True


class DiagnosticoMovimiento(BaseModel):
    fecha: datetime
    descripcion: str


class DiagnosticoFila(BaseModel):
    """One case row of the diagnostic. Carries NO credential material, only booleans."""
    case_id: int
    rol: str
    caratula: str
    tribunal: Optional[str] = None
    estado: str
    abogado_id: Optional[int] = None
    abogado_nombre: Optional[str] = None
    abogado_activo: Optional[bool] = None
    abogado_tiene_credencial: Optional[bool] = None
    last_detail_checked_at: Optional[datetime] = None
    dias_desde_revision: Optional[int] = None
    last_movement_at: Optional[datetime] = None
    movimientos: int
    ultimo_movimiento: Optional[DiagnosticoMovimiento] = None
    veredicto: Literal[
        "sin_credencial", "abogado_inactivo", "nunca_revisada", "latencia", "al_dia"
    ]
    veredicto_detalle: str


#: Cap on diagnosed rows. A company RUT (a bank being sued) matches hundreds of
#: cases -- 512 for one real RUT -- and each row costs a movements query, so an
#: uncapped answer hangs a screen used with a client on the phone. ``total``
#: still reports how many matched, so the screen can say it is showing a slice.
DIAGNOSTICO_MAX_FILAS = 50


class DiagnosticoResponse(BaseModel):
    buscado: str
    encontrado: bool
    total: int
    filas: List[DiagnosticoFila]


class CaseListItem(CaseResponse):
    """A row of ``GET /cases``: the case plus its defendants' RUTs.

    Kept off ``CaseResponse`` because that model is also the detail payload,
    where an always-empty ``ruts`` would read as "no defendant RUT".
    """

    # Defendant (participante "DDO.") RUTs, same shape as the verdicts
    # endpoint, so clients can filter a list by RUT without another request.
    ruts: List[str] = []


class CaseListResponse(BaseModel):
    """Paginated case list."""
    items: List[CaseListItem]
    total: int
    page: int
    per_page: int
    pages: int
    last_sync: Optional[datetime] = None
    # What "activa" means and what the scoped set leaves out (independent of the quick filters).
    activas_definicion: Optional[str] = None
    excluidas: Optional[Excluidas] = None


class CaseSummaryResponse(BaseModel):
    """Category totals over the scoped case set (quick-filter badges)."""
    total: int
    rojo: int
    amarillo: int
    verde: int
    sin_seguimiento: int
    # Out of the semáforo (medidas prejudiciales, non-civil, liberadas): without it the chips
    # never added up to the total.
    gris: int = 0
    abandono: int
    apremio: int
    prescripcion: int
    # Sysgal cobertura chips — cases in the 3 states, bucketed by cobertura.
    sysgal_activo: int = 0
    sysgal_moroso: int = 0
    sysgal_caducado: int = 0
    sysgal_sin_dato: int = 0
    # Causas incorporated from Sysgal with the patrocinio still pending (scoped count).
    patrocinio_pendiente: int = 0
    # Cases Sysgal considers ended (scoped count).
    terminada_sysgal: int = 0
    # Per-matriz counts on the exact base `/cases?matriz=X` lists (Causas chips).
    por_matriz: dict[str, int] = {}
    # Causas whose contract is caducado and that are not terminadas (own chip "Contrato caducado").
    contrato_caducado: int = 0
    activas_definicion: Optional[str] = None
    excluidas: Optional[Excluidas] = None


class FacetAbogado(BaseModel):
    rut: str
    nombre: str


class CaseFacetsResponse(BaseModel):
    """Distinct filter values present in the scoped case set."""
    tribunals: List[str]
    materias: List[str]
    # Active firm lawyers, for the "Abogado" filter. Only a viewer with firm-wide
    # scope (admin/auditor) gets them: a plain lawyer cannot look at a colleague's caseload.
    abogados: List[FacetAbogado] = []


class LitiganteResponse(BaseModel):
    """Party (litigante) for a case."""
    participante: str
    rut: str
    persona_type: str
    nombre: str

    class Config:
        from_attributes = True


class NotificacionResponse(BaseModel):
    """Notification record for a case."""
    rol: str
    estado_notif: str
    tipo_notif: str
    fecha_tramite: Optional[datetime] = None
    tipo_participante: str
    nombre: str
    tramite: str
    obs_fallida: Optional[str] = None

    class Config:
        from_attributes = True


class EscritoResponse(BaseModel):
    """Filing (escrito) record for a case."""
    fecha_ingreso: Optional[datetime] = None
    tipo_escrito: str
    solicitante: str
    tiene_documento: bool
    tiene_anexo: bool
    doc_token: Optional[str] = None

    class Config:
        from_attributes = True


class ExhortoResponse(BaseModel):
    """Exhorto/rogatory letter record for a case."""
    rol_origen: str
    tipo_exhorto: str
    rol_destino: str
    fecha_ordena: Optional[datetime] = None
    fecha_ingreso: Optional[datetime] = None
    tribunal_destino: str
    estado: str

    class Config:
        from_attributes = True


class CaseEntitiesResponse(BaseModel):
    """Lightweight response containing only the 4 entity lists for a case."""
    litigantes: List[LitiganteResponse]
    notificaciones: List[NotificacionResponse]
    escritos: List[EscritoResponse]
    exhortos: List[ExhortoResponse]


class DocumentListItem(BaseModel):
    """Single document row returned by the list endpoint."""
    id: int
    doc_type: Optional[str] = None
    pjud_endpoint: Optional[str] = None
    filename: Optional[str] = None
    status: str
    available: bool
    download_url: str
    # Filing date in the expediente = the linked movement's date. None for
    # case-level static docs (texto_demanda, cert_envio, ebook) which have no
    # movement and no date in PJUD's data. (Named doc_date, not date, to avoid
    # shadowing the imported `date` type in the annotation.)
    doc_date: Optional[date] = None

    class Config:
        from_attributes = True


class TimelineEventResponse(BaseModel):
    """Single merged lifecycle event for a case's timeline."""
    date: datetime
    kind: Literal[
        "movimiento",
        "documento",
        "plazo",
        "alerta",
        "escrito",
        "notificacion",
        "exhorto",
        "documento_generado",
    ]
    title: str
    description: Optional[str] = None
    ref_id: Optional[int] = None
    status: Optional[str] = None
    # Nested events — documents filed under a movement appear as its children.
    children: List["TimelineEventResponse"] = []


class CaseTimelineResponse(BaseModel):
    """Paginated, merged case lifecycle timeline."""
    items: List[TimelineEventResponse]
    total: int
    page: int
    per_page: int
    pages: int


class WindowResolution(BaseModel):
    """A court act dictated inside the excepciones window (see window_resolutions)."""
    date: str
    description: str
    requires_action: bool
    status: str
    due_date: Optional[str] = None
    resolved_on: Optional[str] = None
    resolved_by: Optional[str] = None


class LiberacionSummary(BaseModel):
    """Most recent liberación request of a case (any estado)."""
    id: int
    estado: Literal["pendiente", "aplicado", "rechazado"]
    target_semaforo: str
    motivo: Optional[str] = None
    requested_by_name: Optional[str] = None
    created_at: datetime
    approved_by_name: Optional[str] = None
    aplicado_at: Optional[datetime] = None
    rechazado_by_name: Optional[str] = None
    rechazo_motivo: Optional[str] = None
    # Applied AND the case's override is still set (not yet expired by a new court act).
    vigente: bool = False


class CaseDetailResponse(BaseModel):
    """Case with movements and all scraped entity lists."""
    case: CaseResponse
    movements: List[MovementResponse]
    movements_count: int
    litigantes: List[LitiganteResponse]
    litigantes_count: int
    notificaciones: List[NotificacionResponse]
    notificaciones_count: int
    escritos: List[EscritoResponse]
    escritos_count: int
    exhortos: List[ExhortoResponse]
    exhortos_count: int
    # Stage value -> ISO date the stage was reached (see MovementClassifier.stage_history).
    stage_dates: dict[str, str] = {}
    # Court acts of the excepciones window; [] outside it (see _window_resolutions).
    window_resolutions: List[WindowResolution] = []
    liberacion: Optional[LiberacionSummary] = None
    # Sysgal payment state; null when the case has no Sysgal causa. Display only.
    estado_pago: Optional[EstadoPagoResponse] = None


# ============================================================================
# SYSGAL COBERTURA (derived tag for cases in abandono/apremio/prescripción)
# ============================================================================

# Cases in any of the 3 states that get a Sysgal cobertura tag.
_SYSGAL_STATE_FLAGS = or_(
    Case.abandono_disponible.is_(True),
    Case.en_apremio.is_(True),
    Case.prescripcion_cumplida.is_(True),
)

# When a case has several demandados with different coberturas, the tag shows
# the most-covered one (any demandado with active coverage covers the causa).
_COBERTURA_PRIORITY = {c: i for i, c in enumerate(COBERTURAS)}


_RUT_SHAPE = re.compile(r"^\d{6,8}-[\dK]$")


def _defendant_rut_clause(q: str):
    """EXISTS clause matching ``q`` against a defendant RUT, or None.

    Only a term that looks like a whole RUT (after ``clean_rut``) produces a
    clause, so plain-text searches keep their exact SQL and a partial number
    never turns into a RUT lookup. Equality on both sides normalised: the user
    pastes ``12.345.678-9``, litigantes store ``12345678-9``. Defendant only
    ("DDO."): the plaintiff is usually the bank and would match every case it
    sues.
    """
    cleaned = clean_rut(q)
    if not _RUT_SHAPE.match(cleaned):
        return None
    return (
        select(1)
        .where(
            CaseLitigante.case_id == Case.id,
            CaseLitigante.participante == "DDO.",
            CaseLitigante.rut == cleaned,
        )
        .exists()
    )


def _defendant_ruts_by_case(db: Session, case_ids) -> dict[int, list[str]]:
    """Defendant RUTs per case id, one query for all ids (never per case)."""
    ids = list(case_ids)
    if not ids:
        return {}
    rows = (
        db.query(CaseLitigante.case_id, CaseLitigante.rut)
        .filter(
            CaseLitigante.case_id.in_(ids),
            CaseLitigante.participante == "DDO.",
            CaseLitigante.rut.isnot(None),
            CaseLitigante.rut != "",
        )
        .distinct()
        .all()
    )
    by_case: dict[int, list[str]] = {}
    for case_id, rut in rows:
        by_case.setdefault(case_id, []).append(rut)
    for ruts in by_case.values():
        ruts.sort()
    return by_case


def _sysgal_bloqueo_by_case(db: Session, case_ids) -> dict[int, Optional[str]]:
    """``{case_id: motivo_bloqueo}`` for the cases with a blocked, non-eliminada Sysgal causa (one query).

    Absent = not blocked. Several blocked causas: the most recently updated motivo wins, but a
    known motivo is never replaced by a null one.
    """
    ids = list(case_ids)
    if not ids:
        return {}
    rows = (
        db.query(SysgalCausa.case_id, SysgalCausa.motivo_bloqueo)
        .filter(
            SysgalCausa.case_id.in_(ids),
            SysgalCausa.bloqueada.is_(True),
            SysgalCausa.eliminada.is_(False),
        )
        .order_by(func.coalesce(SysgalCausa.sysgal_updated_at, datetime.min), SysgalCausa.id)
        .all()
    )
    by_case: dict[int, Optional[str]] = {}
    for case_id, motivo in rows:
        by_case[case_id] = motivo or by_case.get(case_id)
    return by_case


def _bloqueo_fields(bloqueos: dict[int, Optional[str]], case_id: int) -> dict:
    """Kwargs for CaseResponse from a ``_sysgal_bloqueo_by_case`` result."""
    return {"sysgal_bloqueada": case_id in bloqueos, "sysgal_motivo_bloqueo": bloqueos.get(case_id)}


def _case_in_sysgal_states(case: Case) -> bool:
    return bool(case.abandono_disponible or case.en_apremio or case.prescripcion_cumplida)


def _sysgal_info_by_case(db: Session, case_ids, today: Optional[date] = None) -> dict:
    """Per-case cobertura detail (estado_codigo, vigencia, synced_at) from the DDO RUT inference.

    The rule lives in ``app.services.contrato_estado.ddo_info_by_case`` (also the fallback source of the
    stored ``cases.contrato_estado``). Callers restrict ``case_ids`` to cases in the 3 states.
    """
    return ddo_info_by_case(db, case_ids, today)


def _contrato_clause(estado: str):
    """``contrato_estado == estado``; a never-computed NULL counts as ``sin_dato``."""
    if estado == "sin_dato":
        return or_(Case.contrato_estado == "sin_dato", Case.contrato_estado.is_(None))
    return Case.contrato_estado == estado


def _cobertura_scope(estado: str, terminada_sysgal: Optional[bool] = None) -> list:
    """Conditions of ``?cobertura=``/``?contrato=`` ``estado`` over the 3-state subset or not (see callers).

    ``caducado`` is its own set (out of the activas); any other state is read within the activas.
    Terminadas stay out unless ``?terminada_sysgal`` was given (the explicit request wins).
    """
    clause = [_contrato_clause(estado)]
    if terminada_sysgal is None:
        clause.append(CASE_ACTIVA_FILTER if estado != "caducado" else Case.terminada_en_sysgal.is_(False))
    return clause


def _sysgal_summary_counts(base_query) -> dict:
    """Cobertura chip counts over the scoped set (cases in the 3 states), from the stored contrato_estado.

    activo/moroso/sin_dato count within the activas; caducado counts the caducadas that are not terminadas.
    """
    counts = {c: 0 for c in COBERTURAS}
    rows = (
        base_query.filter(_SYSGAL_STATE_FLAGS, Case.terminada_en_sysgal.is_(False))
        .with_entities(Case.contrato_estado, func.count(Case.id))
        .group_by(Case.contrato_estado)
        .all()
    )
    for estado, n in rows:
        counts[estado if estado in counts else "sin_dato"] += n
    return counts


def _sysgal_fields(info: Optional[dict], case: Optional[Case] = None) -> dict:
    """Kwargs for CaseResponse from a ``_sysgal_info_by_case`` entry (or None).

    The cobertura tag is the STORED ``contrato_estado`` (one source for the tag, the chips and the filters);
    the detail fields (code, vigencia, synced_at) still come from the DDO lookup. A 3-state case whose state
    came from Sysgal's own client RUT (no DDO info) still gets its tag when the state is a real one.
    """
    stored = case.contrato_estado if case is not None else None
    if not info:
        if stored in ("activo", "moroso", "caducado"):
            return {"sysgal_cobertura": stored}
        return {}
    return {
        "sysgal_cobertura": stored or info["cobertura"],
        "sysgal_estado_codigo": info["estado_codigo"],
        "sysgal_vigencia_hasta": info["vigencia_hasta"],
        "sysgal_synced_at": info["synced_at"],
    }


# ============================================================================
# ENDPOINTS
# ============================================================================


def _scoped_cases_query(
    db: Session,
    current_lawyer: dict,
    competencia: Optional[str] = None,
    status_filter: Optional[str] = None,
    abogado_rut: Optional[str] = None,
):
    """Build the scoped Case query shared by list/summary/facets.

    Applies the SAME visibility scope (resolve_case_scope + apply_case_scope)
    and the same competencia/status/abogado_rut handling as ``list_cases``.
    Returns ``(query, lawyer_id, scope)`` so callers that need the lawyer id or
    scope (e.g. last_sync in list_cases) don't re-resolve them.
    """
    lawyer_id = _resolve_lawyer_id(db, current_lawyer)
    if not lawyer_id:
        raise HTTPException(status_code=401, detail="Invalid token: no lawyer_id")

    scope = resolve_case_scope(db, current_lawyer)

    query = db.query(Case)
    query = apply_case_scope(query, scope)

    if competencia:
        query = query.filter(Case.competencia == competencia)
    if status_filter:
        query = query.filter(Case.status == status_filter)

    if abogado_rut:
        from app.services.lawyer_roster import case_ids_for_abogado
        account_lawyer = db.get(Lawyer, lawyer_id)
        if account_lawyer:
            allowed_ids = case_ids_for_abogado(db, account_lawyer.rut, abogado_rut)
            query = query.filter(Case.id.in_(list(allowed_ids)))

    # Year floor — the firm only works cases from DETAIL_MIN_YEAR onward (the
    # scraper never details older ones, and the UI hid them client-side via
    # rolYearOk). Enforce it server-side so the paginated list/summary/facets all
    # exclude pre-floor cases consistently. Exclude only ROLs that END in a
    # 4-digit year below the floor; ROLs without a -YYYY suffix fail open (kept),
    # mirroring sync_service._year_ok. LIKE-exclusion runs on Postgres + SQLite.
    from app.config import settings
    min_year = settings.DETAIL_MIN_YEAR
    if min_year and min_year > 0:
        old_years = [Case.rol.like(f"%-{y}") for y in range(2000, min_year)]
        if old_years:
            query = query.filter(not_(or_(*old_years)))

    return query, lawyer_id, scope


MATRICES = ("M1 Baja", "M1 Alta", "M2", "M3")


def _matriz_scope_filters(terminada_sysgal: Optional[bool] = None) -> list:
    """Extra list conditions that accompany `?matriz=`: only causas activas (not terminada en Sysgal, contract
    not caducado) unless ?terminada_sysgal was given explicitly. Shared with /summary `por_matriz`."""
    return [CASE_ACTIVA_FILTER] if terminada_sysgal is None else []


def _apply_matriz_filter(query, matriz: str, terminada_sysgal: Optional[bool] = None):
    """The `?matriz=` list filter."""
    return query.filter(Case.matriz == matriz, *_matriz_scope_filters(terminada_sysgal))


def _por_matriz_counts(base) -> dict[str, int]:
    """Counts per matriz in ONE grouped query over the list's scoped base."""
    rows = (
        base.filter(Case.matriz.in_(MATRICES), *_matriz_scope_filters())
        .with_entities(Case.matriz, func.count(Case.id))
        .group_by(Case.matriz)
        .all()
    )
    counts = dict(rows)
    return {m: counts.get(m, 0) for m in MATRICES}


@router.get("", response_model=CaseListResponse)
async def list_cases(
    page: int = Query(1, ge=1),
    per_page: int = Query(20, ge=1, le=100),
    competencia: Optional[str] = Query(None, description="Filter by competencia: civil, laboral, penal"),
    status_filter: Optional[str] = Query(None, alias="status", description="Filter by status: active, closed"),
    abogado_rut: Optional[str] = Query(None, description="Filter to cases where this RUT is a firm-side abogado"),
    q: Optional[str] = Query(None, description="Case-insensitive search over rol/plaintiff/defendant"),
    sem: Optional[str] = Query(
        None,
        description=(
            "Semáforo/category quick-filter: rojo|amarillo|verde|gris|sin-seguimiento|"
            "abandono|apremio|prescripcion. 'todas'/unknown are ignored."
        ),
    ),
    tribunal: Optional[str] = Query(None, description="Filter by court (tribunal) name"),
    materia: Optional[str] = Query(None, description="Filter by procedure (materia)"),
    cobertura: Optional[Literal["activo", "moroso", "caducado", "sin_dato"]] = Query(
        None,
        description=(
            "Sysgal cobertura filter (cases in abandono/apremio/prescripción only): "
            "activo|moroso|caducado|sin_dato."
        ),
    ),
    matriz: Optional[str] = Query(
        None, description="Filter by matriz de clasificación: M1 Baja, M1 Alta, M2, M3"
    ),
    asignado: Optional[bool] = Query(
        None,
        description=(
            "Filter by asignación override: true = has assigned_lawyer_id set "
            "(reassigned), false = not reassigned (effective lawyer = lawyer_id)."
        ),
    ),
    incumplido: Optional[bool] = Query(
        None,
        description=(
            "Filter by plazo_fatal_incumplido: true = only cases where the firm "
            "lost an actionable fatal deadline, false = only the rest. Does not "
            "depend on next_deadline_at."
        ),
    ),
    patrocinio_pendiente: Optional[bool] = Query(
        None,
        description=(
            "Filter by patrocinio_pendiente: true = incorporated from Sysgal, patrocinio not "
            "accredited in PJUD yet; false = the rest."
        ),
    ),
    terminada_sysgal: Optional[bool] = Query(
        None,
        description=(
            "Filter by terminada_en_sysgal: true = Sysgal knows the causa and considers it ended; "
            "false = the rest."
        ),
    ),
    contrato: Optional[Literal["activo", "moroso", "caducado", "sin_dato"]] = Query(
        None,
        description=(
            "Filter by the stored contract state of the client: activo|moroso|caducado|sin_dato. "
            "'caducado' lists the causas left out of the activas (terminadas stay out unless "
            "?terminada_sysgal is given)."
        ),
    ),
    sort_by: Optional[Literal["criticidad", "ultima_actuacion", "updated_at"]] = Query(
        None,
        description=(
            "Sort order. 'criticidad' orders by next_deadline_at ASC NULLS LAST "
            "(most-urgent first). 'ultima_actuacion' orders by last_movement_at "
            "DESC NULLS LAST (most-recent actuación first). Default: updated_at DESC."
        ),
    ),
    movimiento_nuevo: Optional[bool] = Query(
        None,
        description=(
            "true -> only causas with an unread movement alert (alerts.movement_id set, "
            "unread) for the current lawyer."
        ),
    ),
    current_lawyer: dict = Depends(get_current_lawyer),
    db: Session = Depends(get_db),
):
    """
    List all cases for the authenticated lawyer.

    Returns cases from database (fast). Use /sync to refresh from PJUD.
    """
    # Scoped base query (shared with /summary and /facets). Applies visibility
    # scope + the existing competencia/status/abogado_rut handling, and returns
    # the resolved lawyer_id/scope for the last_sync lookup below.
    query, lawyer_id, scope = _scoped_cases_query(
        db,
        current_lawyer,
        competencia=competencia,
        status_filter=status_filter,
        abogado_rut=abogado_rut,
    )

    # What the scoped set leaves out of the activas (before any quick filter), for the response.
    excluidas = excluidas_query(query)

    # N+1 kill: eager-load the court so building CourtInfo per row is free.
    query = query.options(joinedload(Case.court))

    # Free-text search over rol / plaintiff / defendant (case-insensitive),
    # plus the defendant's RUT when the term is shaped like one.
    if q and q.strip():
        term = f"%{q.strip()}%"
        text_match = or_(
            Case.rol.ilike(term),
            Case.plaintiff.ilike(term),
            Case.defendant.ilike(term),
        )
        rut_match = _defendant_rut_clause(q)
        query = query.filter(or_(text_match, rut_match) if rut_match is not None else text_match)

    # Semáforo / category quick-filter.
    if sem == "rojo":
        query = query.filter(Case.semaforo == "rojo")
    elif sem == "amarillo":
        query = query.filter(Case.semaforo == "amarillo")
    elif sem == "verde":
        query = query.filter(Case.semaforo == "verde")
    elif sem == "gris":
        query = query.filter(Case.semaforo == "gris")
    elif sem == "sin-seguimiento":
        query = query.filter(Case.semaforo.is_(None))
    elif sem == "abandono":
        query = query.filter(Case.abandono_disponible.is_(True))
    elif sem == "apremio":
        query = query.filter(Case.en_apremio.is_(True))
    elif sem == "prescripcion":
        query = query.filter(Case.prescripcion_cumplida.is_(True))
    # "todas"/None/unknown -> no filter

    # Tribunal filter via court_id subquery (keeps the count exact — no join dupes).
    if tribunal:
        court_ids = db.query(Court.id).filter(Court.name == tribunal)
        query = query.filter(Case.court_id.in_(court_ids))

    # Materia (procedure) filter.
    if materia:
        query = query.filter(Case.procedure == materia)

    # Sysgal cobertura filter — server-side so total/pages stay exact. The id
    # set is derived in Python over the scoped 3-state population (see
    # _sysgal_cobertura_case_ids); an empty set yields an empty page.
    if cobertura:
        query = query.filter(_SYSGAL_STATE_FLAGS, *_cobertura_scope(cobertura, terminada_sysgal))

    # "Terminada en Sysgal" + a contrato chip together list either set (OR), not their intersection
    # (Carla 07/12: both chips on gave an empty list).
    terminada_o_contrato = bool(contrato) and terminada_sysgal is True
    if terminada_o_contrato and contrato:
        query = query.filter(
            or_(Case.terminada_en_sysgal.is_(True), and_(*_cobertura_scope(contrato, terminada_sysgal)))
        )

    # Stored contract state filter (every case, not only the 3 states).
    if contrato and not terminada_o_contrato:
        query = query.filter(*_cobertura_scope(contrato, terminada_sysgal))

    # Matriz de clasificación filter.
    # Terminadas en Sysgal are excluded so the list equals its matriz chip (Sysgal's screen);
    # asking explicitly for ?terminada_sysgal=true overrides that.
    if matriz:
        query = _apply_matriz_filter(query, matriz, terminada_sysgal)

    # Asignación por nivel filter.
    if asignado is True:
        query = query.filter(Case.assigned_lawyer_id.isnot(None))
    elif asignado is False:
        query = query.filter(Case.assigned_lawyer_id.is_(None))

    # Lost-fatal-deadline filter. Reads the flag column only, never
    # next_deadline_at: a flagged case usually has no upcoming deadline.
    if incumplido is True:
        query = query.filter(Case.plazo_fatal_incumplido.is_(True))
    elif incumplido is False:
        query = query.filter(Case.plazo_fatal_incumplido.is_(False))

    # Patrocinio pendiente (incorporated from Sysgal) filter.
    if patrocinio_pendiente is True:
        query = query.filter(Case.patrocinio_pendiente.is_(True))
    elif patrocinio_pendiente is False:
        query = query.filter(Case.patrocinio_pendiente.is_(False))

    # Terminada en Sysgal filter (already ORed above when a contrato chip is also on).
    if terminada_sysgal is True and not terminada_o_contrato:
        query = query.filter(Case.terminada_en_sysgal.is_(True))
    elif terminada_sysgal is False:
        query = query.filter(Case.terminada_en_sysgal.is_(False))

    # Default view = the causas activas. A list that names its own set (?terminada_sysgal, ?contrato=caducado,
    # a caducado ?cobertura) or searches (?q) is never narrowed: excluded causas stay reachable.
    own_set = (
        terminada_sysgal is not None
        or contrato is not None
        or cobertura is not None
        or bool(q and q.strip())
        or matriz is not None  # _apply_matriz_filter already scoped it
    )
    if not own_set:
        query = query.filter(CASE_ACTIVA_FILTER)

    me_id = own_lawyer_id(db, current_lawyer)
    if movimiento_nuevo is True:
        unread = db.query(Alert.case_id).filter(*unread_movement_alert_clause(me_id))
        query = query.filter(Case.id.in_(unread))

    # Get total count
    total = query.count()

    # Apply sort order
    if sort_by == "criticidad":
        # ORDER BY next_deadline_at ASC NULLS LAST — most-critical/soonest first
        order_clause = nullslast(Case.next_deadline_at.asc())
    elif sort_by == "ultima_actuacion":
        # ORDER BY last_movement_at DESC NULLS LAST — most-recent actuación first;
        # cases with no known movement date sink to the bottom.
        order_clause = nullslast(Case.last_movement_at.desc())
    else:
        order_clause = Case.updated_at.desc()

    # Stable secondary sort on the unique id. The primary sort keys
    # (next_deadline_at / updated_at) are non-unique, so without a deterministic
    # tiebreaker pagination is unstable: the same case can land on two pages
    # (duplicates) or fall between pages (omissions) across separate requests.
    # Paginate
    cases = (
        query.order_by(order_clause, Case.id.asc())
        .offset((page - 1) * per_page)
        .limit(per_page)
        .all()
    )
    
    # Get last sync time. Auditor spans the whole firm, so surface the most
    # recent sync across ALL lawyers instead of one account's own history.
    last_sync_query = db.query(SyncHistory).filter(
        SyncHistory.status.in_(["completed", "partial"])
    )
    if scope is not ALL_CASES:
        last_sync_query = last_sync_query.filter(SyncHistory.lawyer_id == lawyer_id)
    last_sync_record = last_sync_query.order_by(SyncHistory.completed_at.desc()).first()
    
    last_sync = last_sync_record.completed_at if last_sync_record else None
    
    # Calculate pages
    pages = (total + per_page - 1) // per_page if total > 0 else 0

    # Sysgal cobertura for this page's 3-state cases (2 queries, no N+1).
    sysgal_ids = [c.id for c in cases if _case_in_sysgal_states(c)]
    sysgal_info = _sysgal_info_by_case(db, sysgal_ids) if sysgal_ids else {}

    # Defendant RUTs for this page (1 query, no N+1).
    ruts_by_case = _defendant_ruts_by_case(db, [c.id for c in cases])

    # Sysgal blocks (e.g. morosidad) for this page (1 query, no N+1).
    bloqueos = _sysgal_bloqueo_by_case(db, [c.id for c in cases])

    # Assigned-lawyer names for this page (1 query, no N+1) — asignación por nivel.
    assigned_ids = {c.assigned_lawyer_id for c in cases if c.assigned_lawyer_id}
    assigned_names = (
        dict(db.query(Lawyer.id, Lawyer.name).filter(Lawyer.id.in_(assigned_ids)).all())
        if assigned_ids
        else {}
    )

    # Effective-lawyer names for this page (1 query, no N+1).
    effective_ids = {c.effective_lawyer_id for c in cases} - {None}
    effective_names = (
        dict(db.query(Lawyer.id, Lawyer.name).filter(Lawyer.id.in_(effective_ids)).all())
        if effective_ids
        else {}
    )

    # Priority marks of the CURRENT lawyer for this page (1 query, no N+1).
    priority_ids = priority_case_ids(db, me_id, [c.id for c in cases])
    # Unread movement alerts of the CURRENT lawyer for this page (1 query, no N+1).
    nuevo_ids = movimiento_nuevo_case_ids(db, me_id, [c.id for c in cases])

    # Build response with court info
    items = []
    for case in cases:
        court_info = None
        if case.court:
            court_info = CourtInfo(
                id=case.court.id,
                name=case.court.name,
                region=case.court.region,
            )
        
        items.append(CaseListItem(
            id=case.id,
            ruts=ruts_by_case.get(case.id, []),
            rol=case.rol,
            competencia=case.competencia or "civil",
            court=court_info,
            plaintiff=case.plaintiff,
            defendant=case.defendant,
            procedure=case.procedure,
            status=case.status,
            filed_at=case.filed_at,
            last_movement_at=case.last_movement_at,
            created_at=case.created_at,
            updated_at=case.updated_at,
            procedural_state=case.procedural_state,
            semaforo=case.semaforo,
            semaforo_motivo=case.semaforo_motivo,
            next_deadline_at=case.next_deadline_at,
            abandono_disponible=case.abandono_disponible or False,
            next_deadline_fatal=case.next_deadline_fatal or False,
            en_apremio=case.en_apremio or False,
            esperando_tribunal=case.esperando_tribunal or False,
            prescripcion_cumplida=case.prescripcion_cumplida or False,
            plazo_fatal_incumplido=case.plazo_fatal_incumplido or False,
            patrocinio_pendiente=case.patrocinio_pendiente or False,
            terminada_en_sysgal=case.terminada_en_sysgal or False,
            contrato_estado=case.contrato_estado,
            es_activa=case.es_activa is not False,
            matriz=case.matriz,
            matriz_etapa=case.matriz_etapa,
            matriz_origen=case.matriz_origen,
            assigned_lawyer_id=case.assigned_lawyer_id,
            assigned_lawyer_nombre=assigned_names.get(case.assigned_lawyer_id),
            asignado=case.assigned_lawyer_id is not None,
            abogado_id=case.effective_lawyer_id,
            abogado_nombre=effective_names.get(case.effective_lawyer_id),
            is_priority=case.id in priority_ids,
            movimiento_nuevo=case.id in nuevo_ids,
            **_bloqueo_fields(bloqueos, case.id),
            **_sysgal_fields(sysgal_info.get(case.id), case if _case_in_sysgal_states(case) else None),
        ))

    return CaseListResponse(
        items=items,
        total=total,
        page=page,
        per_page=per_page,
        pages=pages,
        last_sync=last_sync,
        **activa_fields(excluidas),
    )


class PlazoVencidoSinEscritoItem(BaseModel):
    case_id: int
    rol: Optional[str] = None
    tribunal: Optional[str] = None
    abogado: Optional[str] = None
    deadline_id: int
    tipo: str
    tipo_label: str
    due_date: date
    dias_desde: int
    #: True when the plazo is within the last 60 days, i.e. it still reddens the case.
    enrojece: bool


class PlazosVencidosSinEscritoResponse(BaseModel):
    total: int
    items: List[PlazoVencidoSinEscritoItem]


@router.get("/plazos-vencidos-sin-escrito", response_model=PlazosVencidosSinEscritoResponse)
async def plazos_vencidos_sin_escrito(
    _auditor_rut: str = Depends(require_auditor),
    db: Session = Depends(get_db),
):
    """Fatal plazos lost (``no_cumplido``) that no human has reviewed yet, newest first.

    Admin/auditor only. ``enrojece`` = still within the 60 days that redden the case.
    """
    from app.core.deadlines_config import DEADLINE_LABELS, FATAL_DEADLINE_VALUES
    from app.services import escalamiento_plazos as fase0
    from app.services.deadline_engine import _today_chile

    today = _today_chile()
    rows = (
        db.query(CaseDeadline, Case, Court.name, Lawyer.name)
        .join(Case, Case.id == CaseDeadline.case_id)
        .outerjoin(Court, Court.id == Case.court_id)
        .outerjoin(Lawyer, Lawyer.id == EFFECTIVE_LAWYER_ID)
        .filter(
            CaseDeadline.status == "no_cumplido",
            CaseDeadline.deadline_type.in_(FATAL_DEADLINE_VALUES),
            CaseDeadline.marked_by.is_(None),
            CaseDeadline.marked_at.is_(None),
            CaseDeadline.due_date < today,
            Case.status != "archived",
        )
        .order_by(CaseDeadline.due_date.desc(), CaseDeadline.id.desc())
        .all()
    )
    items = [
        PlazoVencidoSinEscritoItem(
            case_id=case.id,
            rol=case.rol,
            tribunal=court_name,
            abogado=lawyer_name,
            deadline_id=dl.id,
            tipo=dl.deadline_type,
            tipo_label=DEADLINE_LABELS.get(dl.deadline_type, dl.deadline_type),
            due_date=dl.due_date,
            dias_desde=(today - dl.due_date).days,
            enrojece=fase0.reddens(dl, today),
        )
        for dl, case, court_name, lawyer_name in rows
    ]
    return PlazosVencidosSinEscritoResponse(total=len(items), items=items)


@router.get("/diagnostico", response_model=DiagnosticoResponse)
async def diagnostico_causa(
    rol: Optional[str] = Query(None, description="Exact ROL, e.g. C-1234-2024"),
    rut: Optional[str] = Query(None, description="Defendant RUT"),
    current_lawyer: dict = Depends(get_current_lawyer),
    db: Session = Depends(get_db),
):
    """Why does the system not show what the client reports? (admin/auditor only).

    Returns EVERY case row sharing the ROL (or defendant RUT), across all
    lawyers, each with a verdict. READ-ONLY: no PJUD calls, no writes.

    Exposes only WHETHER the assigned lawyer has a credential loaded, never the
    credential itself (no value, ciphertext, hash or length), same rule as
    ``/credentials``.
    """
    from app.config import settings

    scope = resolve_case_scope(db, current_lawyer)
    if scope is not ALL_CASES:
        raise HTTPException(status_code=403, detail="Requiere rol auditor o admin")

    rol_term = (rol or "").strip().upper()
    rut_term = (rut or "").strip()
    if bool(rol_term) == bool(rut_term):
        raise HTTPException(status_code=400, detail="Indica exactamente uno: rol o rut")

    query = apply_case_scope(db.query(Case), scope)
    if rol_term:
        query = query.filter(func.upper(Case.rol) == rol_term)
        buscado = f"ROL {rol_term}"
    else:
        # Normalise BOTH sides (dots, hyphen, spaces, case): the user types
        # "12.345.678-9", case_litigantes stores "12345678-9". A format
        # mismatch here would read as "never ingested", the worst lie this
        # screen can tell, so no raw comparison and no substring match.
        wanted = clean_rut(rut_term).replace("-", "")
        stored = func.upper(
            func.replace(func.replace(func.replace(CaseLitigante.rut, ".", ""), "-", ""), " ", "")
        )
        query = query.filter(
            select(1)
            .where(
                CaseLitigante.case_id == Case.id,
                CaseLitigante.participante == "DDO.",
                stored == wanted,
            )
            .exists()
        )
        buscado = f"RUT {rut_term}"
    total = query.count()
    cases = query.order_by(Case.id).limit(DIAGNOSTICO_MAX_FILAS).all()

    case_ids = [c.id for c in cases]
    lawyers = {
        l.id: l
        for l in db.query(Lawyer).filter(Lawyer.id.in_({c.lawyer_id for c in cases})).all()
    } if cases else {}
    courts = {
        ct.id: ct.name
        for ct in db.query(Court).filter(Court.id.in_({c.court_id for c in cases})).all()
    } if cases else {}
    counts = dict(
        db.query(Movement.case_id, func.count(Movement.id))
        .filter(Movement.case_id.in_(case_ids))
        .group_by(Movement.case_id)
        .all()
    ) if cases else {}

    now = datetime.utcnow()
    filas: List[DiagnosticoFila] = []
    for c in cases:
        ab = lawyers.get(c.lawyer_id)
        # Collapse to a boolean immediately: the secret never leaves this line.
        tiene_credencial = (
            None
            if ab is None
            else bool(ab.encrypted_pjud_password or ab.encrypted_clave_unica_password)
        )
        veredicto, detalle = classify(
            has_lawyer=ab is not None,
            lawyer_active=None if ab is None else bool(ab.is_active),
            lawyer_has_credential=tiene_credencial,
            last_detail_checked_at=c.last_detail_checked_at,
            latency_days=settings.DIAGNOSTICO_LATENCIA_DIAS,
            now=now,
        )
        last = (
            db.query(Movement)
            .filter(Movement.case_id == c.id)
            .order_by(Movement.movement_date.desc(), Movement.id.desc())
            .first()
        )
        filas.append(
            DiagnosticoFila(
                case_id=c.id,
                rol=c.rol,
                caratula=f"{c.plaintiff or ''}/{c.defendant or ''}",
                tribunal=courts.get(c.court_id),
                estado=c.status,
                abogado_id=ab.id if ab else None,
                abogado_nombre=ab.name if ab else None,
                abogado_activo=None if ab is None else bool(ab.is_active),
                abogado_tiene_credencial=tiene_credencial,
                last_detail_checked_at=c.last_detail_checked_at,
                dias_desde_revision=days_since(c.last_detail_checked_at, now),
                last_movement_at=c.last_movement_at,
                movimientos=counts.get(c.id, 0),
                ultimo_movimiento=(
                    DiagnosticoMovimiento(fecha=last.movement_date, descripcion=last.description or "")
                    if last
                    else None
                ),
                veredicto=veredicto,  # type: ignore[arg-type]
                veredicto_detalle=detalle,
            )
        )
    return DiagnosticoResponse(
        buscado=buscado, encontrado=bool(filas), total=total, filas=filas
    )


@router.get("/summary", response_model=CaseSummaryResponse)
async def cases_summary(
    competencia: Optional[str] = Query(None, description="Filter by competencia: civil, laboral, penal"),
    status_filter: Optional[str] = Query(None, alias="status", description="Filter by status: active, closed"),
    abogado_rut: Optional[str] = Query(None, description="Filter to cases where this RUT is a firm-side abogado"),
    current_lawyer: dict = Depends(get_current_lawyer),
    db: Session = Depends(get_db),
):
    """Category totals over the scoped set (respecting competencia/status/
    abogado_rut, but NOT the quick-filters — these are the quick-filter totals).

    Computed with SQL aggregates, never loading rows.
    """
    base, _lawyer_id, _scope = _scoped_cases_query(
        db,
        current_lawyer,
        competencia=competencia,
        status_filter=status_filter,
        abogado_rut=abogado_rut,
    )

    excluidas = excluidas_query(base)
    # Every chip counts within the causas activas, except the two that name an excluded set.
    terminada_sysgal = base.filter(Case.terminada_en_sysgal.is_(True)).count()
    activas = base.filter(CASE_ACTIVA_FILTER)

    # Semáforo buckets in one grouped pass.
    sem_counts = dict(
        activas.with_entities(Case.semaforo, func.count(Case.id))
        .group_by(Case.semaforo)
        .all()
    )

    total = sum(sem_counts.values())
    abandono = activas.filter(Case.abandono_disponible.is_(True)).count()
    apremio = activas.filter(Case.en_apremio.is_(True)).count()
    prescripcion = activas.filter(Case.prescripcion_cumplida.is_(True)).count()
    patrocinio_pendiente = activas.filter(Case.patrocinio_pendiente.is_(True)).count()

    # Sysgal cobertura chips over the 3-state subset (stored contrato_estado).
    sysgal = _sysgal_summary_counts(base)

    return CaseSummaryResponse(
        total=total,
        rojo=sem_counts.get("rojo", 0),
        amarillo=sem_counts.get("amarillo", 0),
        verde=sem_counts.get("verde", 0),
        sin_seguimiento=sem_counts.get(None, 0),
        gris=sem_counts.get("gris", 0),
        abandono=abandono,
        apremio=apremio,
        prescripcion=prescripcion,
        sysgal_activo=sysgal["activo"],
        sysgal_moroso=sysgal["moroso"],
        sysgal_caducado=sysgal["caducado"],
        sysgal_sin_dato=sysgal["sin_dato"],
        patrocinio_pendiente=patrocinio_pendiente,
        terminada_sysgal=terminada_sysgal,
        contrato_caducado=excluidas["contrato_caducado"],
        **activa_fields(excluidas),
        por_matriz=_por_matriz_counts(base),
    )


@router.get("/facets", response_model=CaseFacetsResponse)
async def cases_facets(
    competencia: Optional[str] = Query(None, description="Filter by competencia: civil, laboral, penal"),
    status_filter: Optional[str] = Query(None, alias="status", description="Filter by status: active, closed"),
    abogado_rut: Optional[str] = Query(None, description="Filter to cases where this RUT is a firm-side abogado"),
    current_lawyer: dict = Depends(get_current_lawyer),
    db: Session = Depends(get_db),
):
    """Distinct tribunal (court) names and materias (procedures) present in the
    scoped set, sorted alphabetically, excluding null/empty. Respects
    competencia/status/abogado_rut, not the quick-filters.
    """
    base, _lawyer_id, scope = _scoped_cases_query(
        db,
        current_lawyer,
        competencia=competencia,
        status_filter=status_filter,
        abogado_rut=abogado_rut,
    )

    tribunal_rows = (
        base.join(Court, Case.court_id == Court.id)
        .with_entities(Court.name)
        .distinct()
        .all()
    )
    materia_rows = base.with_entities(Case.procedure).distinct().all()

    tribunals = sorted({name for (name,) in tribunal_rows if name and name.strip()})
    materias = sorted({proc for (proc,) in materia_rows if proc and proc.strip()})

    abogados: List[FacetAbogado] = []
    if scope is ALL_CASES:
        firm = (
            db.query(Lawyer.rut, Lawyer.name)
            .filter(Lawyer.is_firm_lawyer.is_(True), Lawyer.is_active.is_(True))
            .order_by(Lawyer.name)
            .all()
        )
        abogados = [FacetAbogado(rut=rut, nombre=name) for rut, name in firm if rut and name]

    return CaseFacetsResponse(tribunals=tribunals, materias=materias, abogados=abogados)


def _effective_lawyer_name(case: Case) -> Optional[str]:
    """Name of ``Case.effective_lawyer_id`` using the already-mapped relationships."""
    holder = case.assigned_lawyer if case.assigned_lawyer_id is not None else case.lawyer
    return holder.name if holder else None


def _liberacion_summary(db: Session, case: Case) -> Optional[LiberacionSummary]:
    r = (
        db.query(LiberacionRequest)
        .filter(LiberacionRequest.case_id == case.id)
        .order_by(LiberacionRequest.created_at.desc(), LiberacionRequest.id.desc())
        .first()
    )
    if r is None:
        return None
    return LiberacionSummary(
        id=r.id,
        estado=r.estado,
        target_semaforo=r.target_semaforo,
        motivo=r.motivo,
        requested_by_name=r.requested_by_name,
        created_at=r.created_at,
        approved_by_name=r.auditor_aprobado_by_name or r.direccion_aprobado_by_name,
        aplicado_at=r.aplicado_at,
        rechazado_by_name=r.rechazado_by_name,
        rechazo_motivo=r.rechazo_motivo,
        vigente=r.estado == LIB_APLICADO and bool(case.semaforo_override),
    )


@router.get("/{case_id}", response_model=CaseDetailResponse)
async def get_case(
    case_id: int,
    current_lawyer: dict = Depends(get_current_lawyer),
    db: Session = Depends(get_db),
):
    """Get a specific case with its movements."""
    scope = resolve_case_scope(db, current_lawyer)

    case = apply_case_scope(
        db.query(Case).filter(Case.id == case_id), scope
    ).first()
    
    if not case:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Case not found",
        )
    
    # Get movements
    movements = db.query(Movement).filter(
        Movement.case_id == case_id
    ).order_by(Movement.movement_date.desc()).all()

    # Get case-detail entities
    litigantes = db.query(CaseLitigante).filter(
        CaseLitigante.case_id == case_id
    ).all()
    notificaciones = db.query(CaseNotificacion).filter(
        CaseNotificacion.case_id == case_id
    ).all()
    escritos = db.query(CaseEscrito).filter(
        CaseEscrito.case_id == case_id
    ).all()
    exhortos = db.query(CaseExhorto).filter(
        CaseExhorto.case_id == case_id
    ).all()

    # Build court info
    court_info = None
    if case.court:
        court_info = CourtInfo(
            id=case.court.id,
            name=case.court.name,
            region=case.court.region,
        )

    # Sysgal cobertura — same derivation as the list, single case.
    sysgal_info = (
        _sysgal_info_by_case(db, [case.id]).get(case.id)
        if _case_in_sysgal_states(case)
        else None
    )

    case_response = CaseResponse(
        id=case.id,
        rol=case.rol,
        competencia=case.competencia or "civil",
        court=court_info,
        plaintiff=case.plaintiff,
        defendant=case.defendant,
        procedure=case.procedure,
        status=case.status,
        filed_at=case.filed_at,
        last_movement_at=case.last_movement_at,
        created_at=case.created_at,
        updated_at=case.updated_at,
        procedural_state=case.procedural_state,
        semaforo=case.semaforo,
        semaforo_motivo=case.semaforo_motivo,
        next_deadline_at=case.next_deadline_at,
        abandono_disponible=case.abandono_disponible or False,
        next_deadline_fatal=case.next_deadline_fatal or False,
        en_apremio=case.en_apremio or False,
        esperando_tribunal=case.esperando_tribunal or False,
        prescripcion_cumplida=case.prescripcion_cumplida or False,
        plazo_fatal_incumplido=case.plazo_fatal_incumplido or False,
        patrocinio_pendiente=case.patrocinio_pendiente or False,
        terminada_en_sysgal=case.terminada_en_sysgal or False,
        contrato_estado=case.contrato_estado,
        es_activa=case.es_activa is not False,
        matriz=case.matriz,
        matriz_etapa=case.matriz_etapa,
        matriz_origen=case.matriz_origen,
        assigned_lawyer_id=case.assigned_lawyer_id,
        assigned_lawyer_nombre=case.assigned_lawyer.name if case.assigned_lawyer else None,
        asignado=case.assigned_lawyer_id is not None,
        abogado_id=case.effective_lawyer_id,
        abogado_nombre=_effective_lawyer_name(case),
        is_priority=bool(priority_case_ids(db, own_lawyer_id(db, current_lawyer), [case.id])),
        **_bloqueo_fields(_sysgal_bloqueo_by_case(db, [case.id]), case.id),
        **_sysgal_fields(sysgal_info, case if _case_in_sysgal_states(case) else None),
    )

    movements_response = [
        MovementResponse(
            id=m.id,
            folio=m.folio,
            stage=m.stage,
            procedure=m.procedure,
            description=m.description,
            movement_date=m.movement_date,
            created_at=m.created_at,
        )
        for m in movements
    ]

    return CaseDetailResponse(
        case=case_response,
        movements=movements_response,
        movements_count=len(movements),
        stage_dates=_stage_dates(case, movements),
        window_resolutions=_window_resolutions(case, movements),
        liberacion=_liberacion_summary(db, case),
        estado_pago=(
            EstadoPagoResponse(**asdict(pago))
            if (pago := estado_pago_por_case(db, [case.id]).get(case.id))
            else None
        ),
        litigantes=[LitiganteResponse.model_validate(r) for r in litigantes],
        litigantes_count=len(litigantes),
        notificaciones=[NotificacionResponse.model_validate(r) for r in notificaciones],
        notificaciones_count=len(notificaciones),
        escritos=[EscritoResponse.model_validate(r) for r in escritos],
        escritos_count=len(escritos),
        exhortos=[ExhortoResponse.model_validate(r) for r in exhortos],
        exhortos_count=len(exhortos),
    )


def _stage_dates(case: Case, movements: list) -> dict[str, str]:
    """Stage value -> ISO date reached, from the already-loaded movements.

    A medida prejudicial has no ejecutivo flow, so it gets no dates.
    """
    if is_medida_prejudicial(case.procedure):
        return {}
    history = MovementClassifier().stage_history(movements, date.today())
    return {state.value: reached.isoformat() for state, reached in history}


def _window_resolutions(case: Case, movements: list) -> list[dict]:
    """Resolutions of the excepciones window, from the already-loaded movements."""
    from app.config import settings

    if case.procedural_state not in ("excepciones", "notificado"):
        return []
    if is_medida_prejudicial(case.procedure):
        return []
    if not any(is_excepciones_filing(m) for m in movements):
        return []
    return window_resolutions(
        movements, date.today(), parse_extended_from(settings.PODER_EXTENDED_FROM)
    )


@router.get("/{case_id}/movements", response_model=List[MovementResponse])
async def get_case_movements(
    case_id: int,
    current_lawyer: dict = Depends(get_current_lawyer),
    db: Session = Depends(get_db),
):
    """Get all movements for a case."""
    scope = resolve_case_scope(db, current_lawyer)

    # Verify case is visible to the caller (own case, or any case for auditor)
    case = apply_case_scope(
        db.query(Case).filter(Case.id == case_id), scope
    ).first()
    
    if not case:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Case not found",
        )
    
    movements = db.query(Movement).filter(
        Movement.case_id == case_id
    ).order_by(Movement.movement_date.desc()).all()
    
    return [
        MovementResponse(
            id=m.id,
            folio=m.folio,
            stage=m.stage,
            procedure=m.procedure,
            description=m.description,
            movement_date=m.movement_date,
            created_at=m.created_at,
        )
        for m in movements
    ]


@router.get("/{case_id}/detail-entities", response_model=CaseEntitiesResponse)
async def get_case_detail_entities(
    case_id: int,
    current_lawyer: dict = Depends(get_current_lawyer),
    db: Session = Depends(get_db),
):
    """Get only the 4 entity lists for a case (litigantes, notificaciones, escritos, exhortos)."""
    scope = resolve_case_scope(db, current_lawyer)

    # Verify case is visible to the caller (own case, or any case for auditor)
    case = apply_case_scope(
        db.query(Case).filter(Case.id == case_id), scope
    ).first()

    if not case:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Case not found",
        )

    litigantes = db.query(CaseLitigante).filter(
        CaseLitigante.case_id == case_id
    ).all()
    notificaciones = db.query(CaseNotificacion).filter(
        CaseNotificacion.case_id == case_id
    ).all()
    escritos = db.query(CaseEscrito).filter(
        CaseEscrito.case_id == case_id
    ).all()
    exhortos = db.query(CaseExhorto).filter(
        CaseExhorto.case_id == case_id
    ).all()

    return CaseEntitiesResponse(
        litigantes=[LitiganteResponse.model_validate(r) for r in litigantes],
        notificaciones=[NotificacionResponse.model_validate(r) for r in notificaciones],
        escritos=[EscritoResponse.model_validate(r) for r in escritos],
        exhortos=[ExhortoResponse.model_validate(r) for r in exhortos],
    )


@router.get("/{case_id}/documents", response_model=List[DocumentListItem])
async def list_case_documents(
    case_id: int,
    current_lawyer: dict = Depends(get_current_lawyer),
    db: Session = Depends(get_db),
):
    """List all documents for a case.

    Returns document rows with a pre-built download URL for each one.
    ``available`` is ``True`` for every status except ``"unavailable"``.
    """
    scope = resolve_case_scope(db, current_lawyer)

    case = apply_case_scope(
        db.query(Case).filter(Case.id == case_id), scope
    ).first()

    if not case:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Case not found",
        )

    docs = db.query(Document).filter(Document.case_id == case_id).all()

    # Map movement_id -> filing date (movement_date) for docs linked to a
    # movement — the real "when it appeared in the expediente" date. Batched to
    # avoid N+1. Case-level static docs have no movement_id → date stays None.
    mv_ids = {doc.movement_id for doc in docs if doc.movement_id}
    mv_dates: dict[int, date] = {}
    if mv_ids:
        for mid, mdate in (
            db.query(Movement.id, Movement.movement_date)
            .filter(Movement.id.in_(mv_ids))
            .all()
        ):
            if mdate is not None:
                mv_dates[mid] = mdate.date()

    items = [
        DocumentListItem(
            id=doc.id,
            doc_type=doc.doc_type,
            pjud_endpoint=doc.pjud_endpoint,
            filename=doc.filename,
            status=doc.status,
            available=(doc.status != "unavailable"),
            download_url=f"/api/v1/documents/{doc.id}/download",
            doc_date=mv_dates.get(doc.movement_id) if doc.movement_id else None,
        )
        for doc in docs
    ]

    # Order by document date, newest first (matching how movements are listed).
    # Case-level docs (texto_demanda, ebook…) have no movement date → doc_date is
    # None; they sort last via date.min.
    items.sort(key=lambda it: it.doc_date or date.min, reverse=True)
    return items


@router.get("/{case_id}/timeline", response_model=CaseTimelineResponse)
async def get_case_timeline(
    case_id: int,
    page: int = Query(1, ge=1),
    per_page: int = Query(30, ge=1, le=100),
    current_lawyer: dict = Depends(get_current_lawyer),
    db: Session = Depends(get_db),
):
    """Return the merged case lifecycle timeline, most-recent-first.

    Read-only aggregation across Movement, Document, CaseDeadline, CaseEscrito,
    CaseNotificacion, and CaseExhorto — no new table is written to or read from;
    every row already exists elsewhere. Documents are dated by their linked
    movement's date (real filing date), not the ingestion timestamp. Alerts are
    excluded: they duplicate the movements/entities already in the feed.

    Scope: INBOUND / OPERATIONAL traceability only (movements detected,
    document ingestion/storage/failure, deadline computation/audit,
    and detected escritos/notificaciones/exhortos). OUTBOUND traceability
    (drafted -> signed -> filed generated documents) is out of scope until
    reqs #3/#4 introduce a data model for that lifecycle.
    """
    scope = resolve_case_scope(db, current_lawyer)

    case = apply_case_scope(
        db.query(Case).filter(Case.id == case_id), scope
    ).first()

    if not case:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Case not found",
        )

    movements = db.query(Movement).filter(Movement.case_id == case_id).all()
    documents = db.query(Document).filter(Document.case_id == case_id).all()
    deadlines = db.query(CaseDeadline).filter(CaseDeadline.case_id == case_id).all()
    escritos = db.query(CaseEscrito).filter(CaseEscrito.case_id == case_id).all()
    notificaciones = db.query(CaseNotificacion).filter(
        CaseNotificacion.case_id == case_id
    ).all()
    exhortos = db.query(CaseExhorto).filter(CaseExhorto.case_id == case_id).all()
    generated_docs = db.query(GeneratedDocument).filter(
        GeneratedDocument.case_id == case_id
    ).all()

    # Real filing date per movement, so each document inherits its movement's date
    # instead of the ingestion timestamp (stored_at). Case-level docs with no
    # movement fall back to the case's own filing date.
    movement_dates = {m.id: m.movement_date for m in movements}

    result = build_case_timeline(
        movements=movements,
        documents=documents,
        deadlines=deadlines,
        escritos=escritos,
        notificaciones=notificaciones,
        exhortos=exhortos,
        generated_documents=generated_docs,
        movement_dates=movement_dates,
        default_document_date=case.filed_at,
        page=page,
        per_page=per_page,
    )

    return CaseTimelineResponse(
        items=[
            TimelineEventResponse(**event.model_dump()) for event in result.items
        ],
        total=result.total,
        page=result.page,
        per_page=result.per_page,
        pages=result.pages,
    )


@router.delete("/{case_id}", status_code=status.HTTP_204_NO_CONTENT)
async def archive_case(
    case_id: int,
    current_lawyer: dict = Depends(get_current_lawyer),
    db: Session = Depends(get_db),
):
    """Archive a case (soft delete).

    Approach C: Case.lawyer_id is the firm's single bookkeeping owner, so it
    no longer distinguishes which lawyer may archive a case. Authorization
    is litigante-based instead: auditor/admin (firm-wide) OR the acting
    lawyer is an abogado-of-record litigante on the case
    (``acting_lawyer_is_case_abogado``). Returns 404 (not 403) when
    unauthorized to avoid leaking case existence, matching prior behavior.
    """
    from app.services.lawyer_roster import acting_lawyer_is_case_abogado

    sub = current_lawyer.get("sub") or current_lawyer.get("lawyer_id")
    if not sub:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")

    if isinstance(sub, int) or (isinstance(sub, str) and sub.isdigit()):
        acting_lawyer = db.query(Lawyer).filter(Lawyer.id == int(sub)).first()
    else:
        acting_lawyer = db.query(Lawyer).filter(Lawyer.rut == sub).first()

    case = db.query(Case).filter(Case.id == case_id).first()

    if not case or not acting_lawyer:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Case not found",
        )

    authorized = acting_lawyer.role in {"auditor", "admin"} or acting_lawyer_is_case_abogado(
        db, case, acting_lawyer.rut
    )
    if not authorized:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Case not found",
        )

    case.status = "archived"
    db.commit()


# ============================================================================
# DOCUMENT GENERATION (system requirement #3, slice 1)
# ============================================================================

DOCX_MEDIA_TYPE = (
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
)


class GenerateDocumentRequest(BaseModel):
    """Body for POST /cases/{case_id}/documents/generate.

    ``document_type`` is a Literal so the supported set stays explicit and
    extensible; unsupported values are rejected by FastAPI with a 422.
    """

    document_type: Literal[
        "escrito_oposicion",
        "abandono_3anios",
        "prescripcion_cuotas",
        "objeta_remate",
    ]


@router.post("/{case_id}/documents/generate")
async def generate_case_document(
    case_id: int,
    body: GenerateDocumentRequest,
    current_lawyer: dict = Depends(get_current_lawyer),
    db: Session = Depends(get_db),
):
    """Generate an editable .docx court filing from a case and stream it back.

    STREAM-ONLY: the document is built on demand and returned as an attachment;
    no Document row is persisted. The lawyer downloads it, edits it, and
    uploads it to PJUD manually. Generation is allowed regardless of the case's
    recommended action — the UI decides how prominently to offer it.
    """
    from app.services.document_generation import (
        FIRM_SIDE_DEMANDANTE,
        build_escrito_oposicion,
        resolve_firm_side,
    )

    scope = resolve_case_scope(db, current_lawyer)
    case = apply_case_scope(
        db.query(Case).filter(Case.id == case_id), scope
    ).first()

    if not case:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Case not found",
        )

    # Resolve the acting lawyer's name/RUT. The JWT ``sub`` is the lawyer's
    # RUT (legacy/test tokens may carry the numeric id); the name is not in the
    # token, so look it up. Missing values become bracketed placeholders in the
    # generated filing.
    sub = current_lawyer.get("sub") or current_lawyer.get("lawyer_id")
    acting_lawyer = None
    if sub is not None:
        if isinstance(sub, int) or (isinstance(sub, str) and str(sub).isdigit()):
            acting_lawyer = db.query(Lawyer).filter(Lawyer.id == int(sub)).first()
        else:
            acting_lawyer = db.query(Lawyer).filter(Lawyer.rut == sub).first()

    acting_lawyer_name = acting_lawyer.name if acting_lawyer else None
    acting_lawyer_rut = (
        acting_lawyer.rut
        if acting_lawyer
        else (sub if isinstance(sub, str) and not sub.isdigit() else None)
    )

    litigantes = db.query(CaseLitigante).filter(
        CaseLitigante.case_id == case_id
    ).all()
    court_name = case.court.name if case.court else None

    # An escrito de oposición is filed BY the ejecutado (art. 459/464 CPC). If the
    # acting lawyer is the creditor's abogado on this case, the document is the
    # wrong instrument — refuse instead of emitting a self-contradicting filing.
    firm_side = resolve_firm_side(litigantes, acting_lawyer_rut)
    if firm_side == FIRM_SIDE_DEMANDANTE:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "El abogado figura como representante del ejecutante en esta causa. "
                "El escrito de oposición de excepciones lo presenta el ejecutado."
            ),
        )

    from app.services.document_templates import (
        TEMPLATE_REGISTRY,
        is_template_document,
        render_template_document,
    )

    safe_rol = re.sub(r"[^A-Za-z0-9]+", "_", case.rol or "sin_rol").strip("_") or "sin_rol"

    if is_template_document(body.document_type):
        # Template-based: render the firm's own .docx model filling {{ variables }}.
        docx_bytes = render_template_document(
            document_type=body.document_type,
            case=case,
            litigantes=litigantes,
            court_name=court_name,
            acting_lawyer_name=acting_lawyer_name,
            acting_lawyer_rut=acting_lawyer_rut,
            acting_lawyer_email=acting_lawyer.email if acting_lawyer else None,
        )
        filename = f"{TEMPLATE_REGISTRY[body.document_type].filename_prefix}_{safe_rol}.docx"
    else:
        docx_bytes = build_escrito_oposicion(
            case=case,
            litigantes=litigantes,
            court_name=court_name,
            acting_lawyer_name=acting_lawyer_name,
            acting_lawyer_rut=acting_lawyer_rut,
            firm_side=firm_side,
        )
        filename = f"oposicion_excepciones_{safe_rol}.docx"

    # Persist a provenance record + the rendered bytes (req #3, slice 2).
    # A storage hiccup must NEVER block the download: on failure we record the
    # attempt with status="failed" and still stream the document.
    from app.config import settings
    from app.services.storage_service import (
        generated_document_key,
        get_storage_backend,
    )

    record = GeneratedDocument(
        case_id=case.id,
        document_type=body.document_type,
        filename=filename,
        content_type=DOCX_MEDIA_TYPE,
        size_bytes=len(docx_bytes),
        status="stored",
        generated_by_rut=acting_lawyer_rut,
        generated_by_name=acting_lawyer_name,
        firm_side=firm_side,
        generated_at=datetime.utcnow(),
    )
    try:
        key = generated_document_key(case.id, body.document_type, docx_bytes)
        storage_uri = get_storage_backend(settings).upload(
            docx_bytes, key, content_type=DOCX_MEDIA_TYPE
        )
        record.storage_key = storage_uri
        db.add(record)
        db.commit()
    except Exception:  # noqa: BLE001 — generation must not fail on a storage hiccup
        logger.exception(
            "Failed to persist generated document for case %s", case.id
        )
        db.rollback()
        record.status = "failed"
        try:
            db.add(record)
            db.commit()
        except Exception:  # noqa: BLE001 — even the failure record is best-effort
            logger.exception(
                "Failed to record generation failure for case %s", case.id
            )
            db.rollback()

    return StreamingResponse(
        io.BytesIO(docx_bytes),
        media_type=DOCX_MEDIA_TYPE,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
