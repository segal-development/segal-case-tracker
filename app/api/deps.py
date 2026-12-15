"""API Dependencies - Authentication, DB Session, etc."""

import hashlib
from datetime import datetime
from typing import Generator, Optional
from fastapi import Depends, Header, HTTPException, Request, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy.orm import Session

from app.core.database import SessionLocal
from app.core.security import decode_access_token

security = HTTPBearer(auto_error=False)


def get_db() -> Generator[Session, None, None]:
    """Database session dependency."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


async def get_current_lawyer(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
    db: Session = Depends(get_db),
):
    """Get current authenticated lawyer from JWT token."""
    if not credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="No authentication provided",
            headers={"WWW-Authenticate": "Bearer"},
        )
    
    token = credentials.credentials
    payload = decode_access_token(token)
    
    if not payload:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    
    # A blocked person (is_active False) loses the session at once, not when the token
    # expires. A missing flag (None) still means active; an unknown subject keeps the
    # previous behaviour (the route that needs the person answers 404 itself).
    from app.models.lawyer import Lawyer

    sub = payload.get("sub") or payload.get("lawyer_id")
    if sub is not None:
        try:
            lawyer = db.query(Lawyer).filter(Lawyer.id == int(sub)).first()
        except (TypeError, ValueError):
            lawyer = db.query(Lawyer).filter(Lawyer.rut == str(sub)).first()
        if lawyer is not None and lawyer.is_active is False:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Cuenta bloqueada",
                headers={"WWW-Authenticate": "Bearer"},
            )
    return payload


async def get_current_rut(payload: dict = Depends(get_current_lawyer)) -> str:
    """The signed-in person's RUT (JWT subject). Goes through ``get_current_lawyer``, so a
    blocked person is refused here too."""
    rut = payload.get("sub")
    if not rut:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token no contiene RUT",
        )
    return str(rut)


async def require_admin(
    current_lawyer: dict = Depends(get_current_lawyer),
    db: Session = Depends(get_db),
) -> str:
    """Allow access only to lawyers with role='admin'.

    Works with real JWT payloads (sub = RUT string) and test mocks
    (sub = numeric lawyer id string).  Returns the lawyer's RUT string.
    Raises 403 if the resolved lawyer is missing or not an admin.
    """
    from app.models.lawyer import Lawyer

    sub = current_lawyer.get("sub") or current_lawyer.get("lawyer_id")
    if not sub:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")

    # Handle numeric id (used by test mocks) or RUT string (real JWT)
    if isinstance(sub, int) or (isinstance(sub, str) and sub.isdigit()):
        lawyer = db.query(Lawyer).filter(Lawyer.id == int(sub)).first()
    else:
        lawyer = db.query(Lawyer).filter(Lawyer.rut == str(sub)).first()

    if lawyer is None or lawyer.role != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Requiere rol admin")

    return str(lawyer.rut)


async def require_evaluaciones_manager(
    current_lawyer: dict = Depends(get_current_lawyer),
    db: Session = Depends(get_db),
) -> str:
    """Allow access to admins OR lawyers with the ``can_manage_evaluaciones`` flag.

    Granular per-user permission gating the Evaluaciones admin endpoints: a
    non-admin lawyer with ``can_manage_evaluaciones=True`` can do everything an
    admin can inside that module (and nothing else). Mirrors ``require_admin``'s
    lawyer resolution — sub = RUT string (real JWT) or numeric id string (test
    mocks). Returns the lawyer's RUT string; raises 403 otherwise.
    """
    from app.models.lawyer import Lawyer

    sub = current_lawyer.get("sub") or current_lawyer.get("lawyer_id")
    if not sub:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")

    # Handle numeric id (used by test mocks) or RUT string (real JWT)
    if isinstance(sub, int) or (isinstance(sub, str) and sub.isdigit()):
        lawyer = db.query(Lawyer).filter(Lawyer.id == int(sub)).first()
    else:
        lawyer = db.query(Lawyer).filter(Lawyer.rut == str(sub)).first()

    if lawyer is None or not (lawyer.role == "admin" or lawyer.can_manage_evaluaciones):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Requiere permiso de Evaluaciones",
        )

    return str(lawyer.rut)


async def require_auditor(
    current_lawyer: dict = Depends(get_current_lawyer),
    db: Session = Depends(get_db),
) -> str:
    """Allow access only to lawyers with role in {'auditor', 'admin'}.

    Admins can do everything auditors can.  Returns the lawyer's RUT string.
    Raises 403 if the resolved lawyer is missing or does not have an allowed role.
    """
    from app.models.lawyer import Lawyer

    sub = current_lawyer.get("sub") or current_lawyer.get("lawyer_id")
    if not sub:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")

    if isinstance(sub, int) or (isinstance(sub, str) and sub.isdigit()):
        lawyer = db.query(Lawyer).filter(Lawyer.id == int(sub)).first()
    else:
        lawyer = db.query(Lawyer).filter(Lawyer.rut == str(sub)).first()

    if lawyer is None or lawyer.role not in {"auditor", "admin"}:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Requiere rol auditor o admin",
        )

    return str(lawyer.rut)


def require_ingest_key(
    x_ingest_key: Optional[str] = Header(default=None, alias="X-Ingest-Key"),
    db: Session = Depends(get_db),
):
    """Validate the ``X-Ingest-Key`` header used by the PJUD browser extension.

    Machine-to-machine credential, distinct from lawyer JWT auth: one
    operator key authorizes ingest calls for all lawyers it manages. The
    key is stored hashed (SHA-256, mirrors ``lawyers.password_hash``) —
    never in plaintext — so lookup is a direct equality match, not a
    per-row bcrypt verify.

    Raises 401 when the header is missing/empty, 403 when it doesn't match
    any active key (unknown or revoked). On success, stamps
    ``last_used_at`` and returns the matched ``IngestKey`` row.
    """
    if not x_ingest_key:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing X-Ingest-Key header",
        )

    from app.models.ingest_key import IngestKey

    key_hash = hashlib.sha256(x_ingest_key.encode()).hexdigest()
    key = db.query(IngestKey).filter(IngestKey.key_hash == key_hash).first()

    if key is None or not key.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid or revoked ingest key",
        )

    key.last_used_at = datetime.utcnow()  # type: ignore[assignment]
    db.commit()
    return key


def firm_lawyer_id(db: Session) -> int:
    """Resolve the firm's canonical ``Lawyer.id`` from ``FIRM_LAWYER_RUT``.

    Centralizes the pattern duplicated at ``deps.py`` (``_resolve_lawyer_id``)
    and ``stats.py``: the firm's canonical
    ``lawyer_id`` is the sole owner of every ``Case`` row (Approach C).
    Defaults to ``"16021492-9"`` when the env var is unset, matching the
    existing auditor-firm convention.

    Raises ``RuntimeError`` when no matching Lawyer row exists rather than
    silently returning ``None`` (which callers could write as a NULL/invalid
    ``lawyer_id``).
    """
    import os

    firm_rut = os.environ.get("FIRM_LAWYER_RUT", "16021492-9")
    from app.models.lawyer import Lawyer

    firm = db.query(Lawyer).filter(Lawyer.rut == firm_rut).first()
    if firm is None:
        raise RuntimeError(
            f"FIRM_LAWYER_RUT={firm_rut!r} has no matching Lawyer row; "
            "cannot resolve the firm's canonical lawyer_id"
        )
    return int(firm.id)


def _resolve_lawyer_id(db: Session, current_lawyer: dict) -> int:
    """Resolve the numeric lawyer id from a JWT payload.

    The JWT ``sub`` is the lawyer RUT (e.g. "16021492-9"); legacy/test tokens
    may carry the numeric id directly. Map the RUT to ``lawyers.id`` via the DB.
    Raises 401 when no subject is present and 404 when the lawyer is unknown.
    """
    sub = current_lawyer.get("sub") or current_lawyer.get("lawyer_id")
    if not sub:
        raise HTTPException(status_code=401, detail="Invalid token")
    if isinstance(sub, int) or (isinstance(sub, str) and sub.isdigit()):
        return int(sub)
    from app.models.lawyer import Lawyer

    lawyer = db.query(Lawyer).filter(Lawyer.rut == sub).first()
    if not lawyer:
        raise HTTPException(status_code=404, detail="Lawyer not found")
    # The auditor is a transversal role: it operates over the firm's full
    # caseload, not its own (it has no cases of its own). Resolve to the firm
    # account so the auditor can see/manage every study case and its deadlines.
    if getattr(lawyer, "role", None) == "auditor":
        import os

        firm_rut = os.environ.get("FIRM_LAWYER_RUT", "16021492-9")
        firm = db.query(Lawyer).filter(Lawyer.rut == firm_rut).first()
        if firm is not None:
            return int(firm.id)
    return int(lawyer.id)


class _AllCasesScope:
    """Sentinel returned by ``resolve_case_scope`` for the auditor role.

    Means "no per-lawyer filter — every case in the study is visible."
    Distinct from any real lawyer id (which is always an ``int``).
    """

    def __repr__(self) -> str:  # pragma: no cover - debug aid only
        return "ALL_CASES"


ALL_CASES = _AllCasesScope()


def _bootstrap_owned_case_ids(db: Session, lawyer_id: int) -> set:
    """Case ids effectively owned by ``lawyer_id`` that have NO
    ``CaseLitigante`` row at all yet.

    Litigantes are populated by a separate detail fetch AFTER a case is
    first ingested (see design ADR-002/pending-detail). Without this
    safety net, a just-synced case would be invisible to its own syncing
    lawyer — a real regression, not just a test-fixture gap — during that
    bootstrap window, purely litigante-based scope would hide it from
    everyone except auditor/admin. This does NOT reintroduce lawyer_id-based
    visibility for cases that already have litigantes: a lawyer who is not
    a litigante on a case that DOES have litigantes still gets no scope
    from this fallback.

    Uses ``EFFECTIVE_LAWYER_ID`` (``COALESCE(assigned_lawyer_id, lawyer_id)``),
    not raw ``Case.lawyer_id``: this is business-facing visibility, so a
    causa reassigned via asignación-por-nivel before it ever gets litigantes
    must show up for its NEW assignee, not the lawyer who originally synced
    it. Contrast with ``existing_by_rol`` in ``app.services.sync_service``,
    which is provenance/dedup and must stay on ``lawyer_id`` unconditionally.
    """
    from app.models.case import EFFECTIVE_LAWYER_ID, Case
    from app.models.case_litigante import CaseLitigante

    own_case_ids = {
        cid for (cid,) in db.query(Case.id).filter(EFFECTIVE_LAWYER_ID == lawyer_id).all()
    }
    if not own_case_ids:
        return set()
    cases_with_litigantes = {
        cid for (cid,) in (
            db.query(CaseLitigante.case_id)
            .filter(CaseLitigante.case_id.in_(own_case_ids))
            .distinct()
            .all()
        )
    }
    return own_case_ids - cases_with_litigantes


def resolve_case_scope(db: Session, current_lawyer: dict):
    """Resolve the case-visibility scope for a READ/aggregation endpoint.

    Returns ``ALL_CASES`` for the auditor role: a transversal role overseeing
    the WHOLE firm, unaffected by per-lawyer attribution.

    For every other role, returns the SET of case ids where the caller is an
    abogado-of-record litigante (``case_ids_for_abogado``), UNION any case
    they own via ``Case.lawyer_id`` that has no litigante rows yet (bootstrap
    window safety net — see ``_bootstrap_owned_case_ids``). Approach C makes
    ``Case.lawyer_id`` the firm's single bookkeeping owner, so once a case
    has litigantes, visibility is entirely litigante-derived — a lawyer who
    is not a litigante on such a case gets no visibility from ``lawyer_id``
    alone.

    Precedence (resolved inside ``case_ids_for_abogado`` /
    ``app.services.lawyer_roster._abogado_litigantes_by_case`` — NOT
    duplicated here): asignación-por-nivel override
    (``Case.assigned_lawyer_id``) > litigante-derived attribution > nothing.
    A reassigned causa therefore moves from the original litigante's scope to
    the new assignee's scope automatically, including for a causa with no
    litigante rows at all (the bootstrap-window fallback above then also
    resolves to the new assignee via ``EFFECTIVE_LAWYER_ID``). ``Case.lawyer_id``
    itself is never part of this precedence.

    Raises 401 when no subject is present and 404 when the lawyer is unknown
    (RUT lookup only — numeric-id tokens have no row to 404 against).
    """
    sub = current_lawyer.get("sub") or current_lawyer.get("lawyer_id")
    if not sub:
        raise HTTPException(status_code=401, detail="Invalid token")

    from app.models.lawyer import Lawyer
    from app.services import lawyer_roster, sysgal_owner

    if isinstance(sub, int) or (isinstance(sub, str) and sub.isdigit()):
        lawyer = db.query(Lawyer).filter(Lawyer.id == int(sub)).first()
        if lawyer is None:
            return set()
    else:
        lawyer = db.query(Lawyer).filter(Lawyer.rut == sub).first()
        if not lawyer:
            raise HTTPException(status_code=404, detail="Lawyer not found")
    if lawyer.role in ("auditor", "admin"):
        return ALL_CASES

    # Cache key carries id AND rut AND role (the lawyer row is still read per
    # request, so a role change or deleted account is never served stale).
    use_cache = lawyer_roster._scope_cache_ttl() > 0
    sysgal_on = sysgal_owner.sysgal_duenio_enabled(db)
    key = ("scope", lawyer.id, lawyer.rut, lawyer.role) + (("sysgal",) if sysgal_on else ())
    if use_cache:
        cached = lawyer_roster._scope_cache_get(key)
        if cached is not None:
            return set(cached)
    sysgal_taken: dict = {}
    sysgal_overridden: set = set()
    if sysgal_on:
        # A case Sysgal assigns to someone else (and no override) is not this lawyer's bootstrap
        # case. Cases Sysgal assigns to this lawyer are already in ``case_ids_for_abogado``.
        from app.models.case import Case

        sysgal_overridden = {
            cid for (cid,) in db.query(Case.id).filter(Case.assigned_lawyer_id.isnot(None)).all()
        }
        sysgal_taken = sysgal_owner.sysgal_primary_owner_by_case(db, competencia="civil")

    def _scope_of(abogado) -> set:
        own = lawyer_roster.case_ids_for_abogado(db, abogado.rut, abogado.rut)
        bootstrap = _bootstrap_owned_case_ids(db, abogado.id)
        if sysgal_on:
            bootstrap -= {
                cid for cid, o in sysgal_taken.items() if o.lawyer_id != abogado.id and cid not in sysgal_overridden
            }
        return own | bootstrap

    if lawyer.role == "procurador":
        # Union of the scopes of the ACTIVE firm lawyers he supports, each computed exactly as
        # that lawyer's own scope (Sysgal precedence included). No links -> empty.
        from app.services import procurador as procurador_svc

        scope = set()
        for abogado in procurador_svc.linked_abogados(db, lawyer.id):
            scope |= _scope_of(abogado)
    else:
        scope = _scope_of(lawyer)
    if use_cache:
        lawyer_roster._scope_cache_put(key, frozenset(scope))
    return scope


def apply_case_scope(query, scope):
    """Apply a ``resolve_case_scope`` result to a query that filters on Case.

    ``scope is ALL_CASES`` -> query returned unchanged (every study case
    visible, auditor). Otherwise ``scope`` is a set of visible case ids
    (litigante-derived) -> ``query.filter(Case.id.in_(scope))``. The query
    must already select or join ``app.models.case.Case``.
    """
    if scope is ALL_CASES:
        return query
    from app.models.case import Case

    return query.filter(Case.id.in_(scope))


# ---------------------------------------------------------------------------
# Procurador default-deny gate
# ---------------------------------------------------------------------------
# A procurador (role 'procurador') may only reach the (method, route template) pairs below;
# every other authenticated request is a 403, so a newly added endpoint is closed to him by
# default. Templates are relative to the API prefix. Unauthenticated/public routes and tokens
# that do not resolve to a procurador are untouched (their own guards answer).
PROCURADOR_ALLOWED = frozenset(
    {
        # session
        ("GET", "/auth/me"),
        ("GET", "/auth/session-status"),
        ("PUT", "/auth/password"),
        ("POST", "/auth/change-password"),
        ("POST", "/auth/web-login"),
        ("POST", "/auth/logout"),
        # semáforo, agenda, cartera of his lawyers
        ("GET", "/stats/me"),
        ("GET", "/stats/data-freshness"),
        ("GET", "/cases/deadlines/semaforo"),
        ("GET", "/cases/{case_id}/deadlines"),
        ("GET", "/calendar"),
        # causas
        ("GET", "/cases"),
        ("GET", "/cases/summary"),
        ("GET", "/cases/facets"),
        ("GET", "/cases/{case_id}"),
        ("GET", "/cases/{case_id}/movements"),
        ("GET", "/cases/{case_id}/detail-entities"),
        ("GET", "/cases/{case_id}/documents"),
        ("GET", "/cases/{case_id}/timeline"),
        ("GET", "/documents/{document_id}"),
        ("GET", "/documents/{document_id}/download"),
        # hitos (writes are further limited inside the endpoints)
        ("GET", "/hitos"),
        ("POST", "/hitos"),
        ("GET", "/hitos/tipos"),
        ("GET", "/hitos/abogados"),
        ("PUT", "/hitos/{hito_id}"),
        ("DELETE", "/hitos/{hito_id}"),
        ("GET", "/hitos/{hito_id}/evidencia"),
        ("PUT", "/hitos/{hito_id}/evidencia"),
        # own page-view audit trail (no data returned)
        ("POST", "/activity/views"),
        # public secret-link pages (no login; the token is the guard)
        ("GET", "/publico/demandas/{token}"),
        ("GET", "/publico/demandas/{token}/{demanda_id}"),
        ("POST", "/publico/demandas/{token}/{demanda_id}/vista"),
        ("GET", "/publico/demandas/{token}/tribunales"),
        ("POST", "/publico/demandas/{token}/busquedas"),
        ("GET", "/publico/demandas/{token}/busquedas"),
        ("GET", "/publico/demandas/{token}/busquedas/actual"),
        ("PATCH", "/publico/demandas/{token}/busquedas/{busqueda_id}/prioridad"),
        ("PUT", "/publico/demandas/{token}/busquedas/{busqueda_id}/activa"),
        ("POST", "/publico/demandas/{token}/busquedas/{busqueda_id}/zip"),
        ("GET", "/publico/demandas/{token}/busquedas/{busqueda_id}/zip"),
        ("GET", "/publico/demandas/{token}/export"),
        ("GET", "/publico/demandas/{token}/pdf/{demanda_id}"),
        ("POST", "/publico/demandas/{token}/{demanda_id}/pdf/solicitar"),
    }
)
PROCURADOR_FORBIDDEN_DETAIL = "Tu perfil de procurador no tiene acceso a esta sección."


async def procurador_gate(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
    db: Session = Depends(get_db),
) -> None:
    if not credentials:
        return
    payload = decode_access_token(credentials.credentials)
    if not payload:
        return
    sub = payload.get("sub") or payload.get("lawyer_id")
    if sub is None:
        return
    from app.models.lawyer import Lawyer

    try:
        lawyer = db.query(Lawyer).filter(Lawyer.id == int(sub)).first()
    except (TypeError, ValueError):
        lawyer = db.query(Lawyer).filter(Lawyer.rut == str(sub)).first()
    if lawyer is None or lawyer.role != "procurador":
        return
    route = request.scope.get("route")
    template = getattr(route, "path", None)
    if template is None:
        return  # no route matched: the 404 is not ours to rewrite
    prefix = request.scope.get("root_path", "") + "/api/v1"
    if template.startswith(prefix):
        template = template[len(prefix):] or "/"
    if (request.method.upper(), template) in PROCURADOR_ALLOWED:
        return
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=PROCURADOR_FORBIDDEN_DETAIL)
