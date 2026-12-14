"""
PJUD Scraper custom exceptions.

Provides granular exception handling for different failure modes.
"""


class PJUDError(Exception):
    """Base exception for all PJUD scraper errors."""
    
    def __init__(self, message: str, cause: Exception | None = None):
        super().__init__(message)
        self.message = message
        self.cause = cause


class LoginError(PJUDError):
    """Raised when PJUD login fails."""
    pass


class LoginPageError(LoginError):
    """Raised when the login POST landed back on PJUD's login page with no
    recognised credential message.

    Retry-able (a rejected captcha token or a transient PJUD hiccup look the
    same), so it is NOT an ``InvalidCredentialsError`` and never alerts the
    supervisor. It is still a *rejected* login, so the scheduler records it in
    the credential vault (``validation_failed`` / ``login_page``) — otherwise
    the vault shows "Válida" for a lawyer whose login bounces every cycle. The
    message carries PJUD's visible text so operators can finally read why.
    """
    pass


class InvalidCredentialsError(LoginError):
    """Raised when PJUD rejects the login because the credentials are wrong.

    Distinct from a generic LoginError (e.g. a rejected captcha token or a
    network hiccup): this one means the stored 2ª clave / Clave Única is
    incorrect or was changed, so the lawyer must update their password —
    retrying will never succeed. The rotator surfaces these so the firm can
    ask that specific lawyer to re-enter their clave.
    """
    pass


class CredentialExpiredError(InvalidCredentialsError):
    """Raised when PJUD requires the lawyer to renew their clave.

    PJUD answers the login POST with a redirect to
    ``home/includes/expiraPass.php`` (password-expiry page) instead of the
    authenticated ``indexN.php``. The credential is not *wrong* but it is
    unusable until the lawyer renews it, so — like ``InvalidCredentialsError`` —
    retrying is pointless and the supervisor must be told. Subclassing keeps
    the existing re-auth handling (credential vault ``validation_failed`` +
    one supervisor alert) without extra wiring.
    """
    pass


class SessionExpiredError(PJUDError):
    """Raised when PJUD session has expired."""
    pass


class ScrapingError(PJUDError):
    """Raised when scraping operation fails."""
    pass


class DetailEmptyError(ScrapingError):
    """The consulta detail modal came back without a ROL, even after a page reload."""


class PartialListingError(ScrapingError):
    """Raised when the list pagination dies AFTER some pages were fetched.

    Carries what was already fetched so the caller can keep it instead of
    losing the whole lawyer's listing. Subclasses ``ScrapingError`` on purpose:
    existing ``except ScrapingError`` callers keep behaving exactly as before.
    """

    def __init__(
        self,
        message: str,
        cases: list,
        failed_page: int,
        total_pages: int | None = None,
        cause: Exception | None = None,
    ):
        super().__init__(message, cause)
        self.cases = cases
        self.failed_page = failed_page
        self.total_pages = total_pages


class SelectorNotFoundError(PJUDError):
    """Raised when a required selector is not found in the page."""
    
    def __init__(self, selector: str, context: str = ""):
        message = f"Selector not found: {selector}"
        if context:
            message += f" (context: {context})"
        super().__init__(message)
        self.selector = selector
        self.context = context


class StructureChangeError(PJUDError):
    """Raised when PJUD HTML structure has changed unexpectedly."""
    
    def __init__(self, expected: str, actual: str, element: str = ""):
        message = f"PJUD structure changed"
        if element:
            message += f" for {element}"
        message += f": expected '{expected}', got '{actual}'"
        super().__init__(message)
        self.expected = expected
        self.actual = actual
        self.element = element


class CircuitOpenError(PJUDError):
    """Raised when circuit breaker is open and requests are being rejected."""
    
    def __init__(self, competencia: str, recovery_time: int):
        message = f"Circuit breaker open for {competencia}. Recovery in {recovery_time}s."
        super().__init__(message)
        self.competencia = competencia
        self.recovery_time = recovery_time


class RateLimitError(PJUDError):
    """Raised when rate limit is exceeded."""

    def __init__(self, wait_time: float):
        message = f"Rate limit exceeded. Wait {wait_time:.1f}s before retrying."
        super().__init__(message)
        self.wait_time = wait_time


class DocumentTokenExpiredError(PJUDError):
    """Raised when a document JWT token has expired or is no longer valid.

    The API layer maps this to HTTP 410 Gone — caller should re-sync the case
    to obtain a fresh token.
    """
    pass


class ConsultaSessionExpired(PJUDError):
    """Raised when consulta_by_rol detects a dead session redirect instead of search results."""


class ConsultaTribunalMismatch(PJUDError):
    """The consulta detail belongs to another tribunal than the expected court.

    A ROL repeats across courts (C-10221-2026 exists in 10 Santiago courts), so a
    detail whose ``Tribunal:`` differs from the case's court is another causa.
    Every caller handles it as "not found" and persists nothing from it.
    """

    def __init__(self, rol: str, expected: str, found: str):
        super().__init__(
            f"consulta_by_rol {rol}: detail tribunal {found!r} is not the expected {expected!r}"
        )
        self.rol = rol
        self.expected = expected
        self.found = found


class SessionNotAuthenticatedError(PJUDError):
    """Raised when session restoration did not produce an authenticated PJUD page.

    This happens when cookies and/or localStorage were restored but the page
    still renders as the login screen (misCausas() is absent), indicating the
    server did not recognise the session.
    """

    def __init__(
        self,
        url: str,
        jquery_present: bool,
        looks_like_login: bool,
    ):
        hint = (
            "The restored session did not yield an authenticated PJUD page "
            "(misCausas() absent). Re-login or verify cookie/localStorage restoration."
        )
        message = (
            f"Not authenticated after session restore. "
            f"url={url}, jquery_present={jquery_present}, "
            f"looks_like_login={looks_like_login}. {hint}"
        )
        super().__init__(message)
        self.url = url
        self.jquery_present = jquery_present
        self.looks_like_login = looks_like_login


class ShapeChallengeError(SessionNotAuthenticatedError):
    """Raised when PJUD serves a Shape/TSPD challenge instead of Mis Causas."""

    def __init__(
        self,
        url: str,
        jquery_present: bool,
        looks_like_login: bool,
        marker: str,
    ):
        super().__init__(
            url=url,
            jquery_present=jquery_present,
            looks_like_login=looks_like_login,
        )
        self.marker = marker
        self.message = (
            f"PJUD Shape/TSPD challenge detected. "
            f"url={url}, marker={marker}, jquery_present={jquery_present}, "
            f"looks_like_login={looks_like_login}. Treat as a PJUD block, not a retryable session error."
        )
        self.args = (self.message,)


class TransientNavigationError(PJUDError):
    """Raised when a PJUD page did not load (DNS, connection, timeout, empty body).

    Deliberately NOT a ``SessionNotAuthenticatedError``/``SessionExpiredError``:
    the credential and session are fine, the network or PJUD simply did not
    answer. Callers should retry with backoff and never re-authenticate on it.
    """

    def __init__(self, url: str, reason: str):
        # This text reaches sync_history.error_message — neutral Spanish, and
        # it must name the real cause (network/PJUD), never authentication.
        message = (
            f"Red o PJUD no disponible: la página no cargó ({reason}). url={url}"
        )
        super().__init__(message)
        self.url = url
        self.reason = reason


class PJUDBlockedError(ShapeChallengeError):
    """PJUD answered with the F5 rejection page ("La URL solicitada ha sido rechazada").

    A station-wide block on the egress IP: it subclasses ``ShapeChallengeError`` so every
    existing handler already refuses to re-login or retry. The scheduler turns it into the
    global pause (``pjud_bloqueo_hasta``).
    """

    def __init__(self, url: str = "", looks_like_login: bool = False):
        super().__init__(
            url=url,
            jquery_present=False,
            looks_like_login=looks_like_login,
            marker="F5 rejection page",
        )
        self.message = (
            f"PJUD rejected the connection (F5 rejection page). url={url}. "
            "Treat as a PJUD block: every PJUD job pauses."
        )
        self.args = (self.message,)


def raise_if_rejected(content, url: str = "") -> None:
    """Raise ``PJUDBlockedError`` when *content* is the F5 rejection page; else do nothing."""
    from app.services import pjud_bloqueo

    if pjud_bloqueo.es_pagina_rechazo(content):
        raise_rejected(url)


def raise_rejected(url: str = "") -> None:
    """Mark the rejection for the scheduler and raise ``PJUDBlockedError``."""
    from app.services import pjud_bloqueo

    pjud_bloqueo.marcar_rechazo()
    exc = PJUDBlockedError(url=url or "")
    exc._pjud_counted = True  # type: ignore[attr-defined]
    try:
        from app.services import pjud_metrics

        pjud_metrics.record_rejection(pjud_metrics.KIND_SHAPE, "rechazo")
    except Exception:  # noqa: BLE001, S110 — measurement only
        pass
    raise exc
