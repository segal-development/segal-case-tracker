"""Document download-and-store service (Slice 2).

Downloads pending documents synchronously within the 1-hour JWT window and
stores them via StorageService.  Failure on any single document is isolated:
the downloader logs a warning, marks that document as 'failed', and continues
with the remaining documents — the sync is never aborted.

Design (ADR-5):
- Runs inside detect_and_sync_movements immediately after persist_from_detail
  while the live browser page and freshly-parsed JWT tokens are still valid.
- Each download is isolated in try/except; a failed document does NOT poison
  the outer sync transaction.
- Rate-limited via an injectable limiter (AsyncSleep or TokenBucketLimiter).
- Gated by settings.DOC_DOWNLOAD_ENABLED (default False in dev/test).
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import List, TYPE_CHECKING

from app.scrapper.pjud.exceptions import SessionExpiredError, SessionNotAuthenticatedError
from app.services.cycle_timing import timed_async
from app.services.document_download_budget import download_with_budget

if TYPE_CHECKING:
    from app.models.document import Document
    from app.services.storage_service import StorageService

logger = logging.getLogger(__name__)


def order_priority_first(docs: List["Document"]) -> List["Document"]:
    """Priority-requested documents first (oldest request first), then the rest.

    Stable: documents without a request keep the caller's order.
    """
    def _requested(d):
        value = getattr(d, "prioridad_solicitada_at", None)
        return value if isinstance(value, datetime) else None

    prioritized = sorted(
        (d for d in docs if _requested(d) is not None), key=_requested
    )
    rest = [d for d in docs if _requested(d) is None]
    return prioritized + rest


class DocumentDownloader:
    """Fetch each pending document from PJUD and store it via StorageService.

    Responsibilities:
    - Gate on ``enabled`` — return immediately when False.
    - Skip docs that are not ``status="pending"`` (already stored, failed, unavailable).
    - Rate-limit between downloads via the injected ``limiter``.
    - Isolate per-document failures: mark ``status="failed"`` and continue.
    """

    # Charged to the cycle's "documents" bucket (no-op outside a worker cycle).
    @timed_async("documents")
    async def download_and_store(
        self,
        pending_docs: List["Document"],
        scraper,
        pjud_session,
        db,
        storage_service: "StorageService",
        limiter,
        enabled: bool,
    ) -> None:
        """Download and store all eligible documents.

        Args:
            pending_docs:    All documents returned by persist_from_detail.
                             Only those with ``status="pending"`` are processed.
            scraper:         CivilScraper (or equivalent) — must expose
                             ``download_document_generic(session, endpoint, doc_type, token)``.
            pjud_session:    Active PJUDSession — forwarded to the scraper.
            db:              SQLAlchemy session for ``doc.status`` updates.
                             This method calls ``db.commit()`` after each
                             document (success or failure) so a crash mid-loop
                             does not leave uncommitted status updates.
            storage_service: StorageService — called with ``upload(doc, bytes)``.
            limiter:         Rate limiter; must expose an async ``wait()`` method.
                             Use a pass-through ``AsyncSleep(0)`` in tests or
                             when the scraper already throttles itself.
            enabled:         DOC_DOWNLOAD_ENABLED flag.  When ``False`` this
                             method returns immediately without touching PJUD.
        """
        if not enabled:
            logger.debug("DocumentDownloader: DOC_DOWNLOAD_ENABLED=False — skipping all")
            return

        for doc in order_priority_first(pending_docs):
            # FIX 6: retry "failed" docs (transient errors); skip "stored" and "unavailable"
            if doc.status not in ("pending", "failed"):
                logger.debug(
                    "DocumentDownloader: skipping doc %s (status=%s)", doc.id, doc.status
                )
                continue

            if not doc.pjud_endpoint or not doc.pjud_token:
                logger.warning(
                    "DocumentDownloader: doc %s has no endpoint/token — marking failed",
                    doc.id,
                )
                doc.status = "failed"
                doc.failed_at = datetime.utcnow()
                db.commit()
                continue

            # Captured while the session is healthy; the failure handler must not
            # read ORM attributes from a possibly poisoned session.
            doc_id = doc.id

            # Rate-limit between downloads.
            await limiter.wait()

            # Token-bucket rate limit (composes with the inter-doc sleep above).
            from app.scrapper.pjud.resilience.rate_limiter import pjud_action_limiter
            await pjud_action_limiter("document").acquire()

            try:
                from app.scrapper.pjud.resilience.integration import resilient_call
                # The budget wraps the coroutine INSIDE resilient_call so every
                # retry attempt gets its own clock; a timeout is a retryable
                # asyncio.TimeoutError and, if it persists, trips the breaker.
                pdf_bytes = await resilient_call(
                    "document_download",
                    lambda: download_with_budget(
                        scraper,
                        session=pjud_session,
                        endpoint=doc.pjud_endpoint,
                        doc_type=doc.doc_type or "resolution",
                        token=doc.pjud_token,
                    ),
                )
                storage_service.upload(doc, pdf_bytes)
                # Extract full-text for search (Slice 1) — non-fatal: a failure
                # here must never break the download/store of the document.
                try:
                    from app.services.pdf_text import extraer_texto_pdf
                    doc.texto = extraer_texto_pdf(pdf_bytes) or None
                    doc.text_extracted_at = datetime.utcnow()
                    _mark_movement_text_available(db, doc)
                except Exception:
                    logger.warning(
                        "text extraction failed for doc %s", doc.id, exc_info=True
                    )
                db.commit()
                logger.info(
                    "DocumentDownloader: stored doc %s (%d bytes) → %s",
                    doc.id,
                    len(pdf_bytes),
                    doc.gcs_path,
                )
            except (SessionExpiredError, SessionNotAuthenticatedError):
                # Session expiry must propagate so the caller can trigger reauth.
                # Swallowing it here would burn O(N) scraper calls against a dead session.
                raise
            except Exception as exc:  # noqa: BLE001 — failure isolation
                # Log the ORIGINAL exception first, with type and traceback, and
                # without touching ORM attributes: after a failed flush/commit the
                # session is poisoned and reading an expired ``doc.id`` would raise
                # PendingRollbackError, hiding the real cause. ``doc_id`` was
                # captured before the try for that reason.
                logger.warning(
                    "DocumentDownloader: failed to download/store doc %s: %s",
                    doc_id,
                    exc,
                    exc_info=True,
                )
                _mark_failed_after_error(db, doc, doc_id)


def _mark_movement_text_available(db, doc: Document) -> None:
    """A movement-linked document just stored non-empty text: its movement's
    derived content changed, so the Sysgal feed serves it once more.

    S7.5: when the movement was stored after ``sysgal_feed_desde``, its
    ``resumen`` is recomputed with the text first. S9.3: with the feed active the
    movement is marked only when its resumen changed, so a text that yields the
    same resumen (e.g. still null) does not re-emit it.
    """
    movement_id = getattr(doc, "movement_id", None)
    if not doc.texto or movement_id is None:
        return
    from app.models.movement import Movement, mark_movement_content_updated
    from app.services import app_settings
    from app.services.resumen_movimiento import corresponde_resumen

    # S5: with the feed active, a movement stored before the activation is not news for
    # Sysgal; its late text must not bring it into the feed (it would arrive without resumen).
    desde = app_settings.sysgal_feed_desde(db)
    if desde is not None:
        movement = db.get(Movement, movement_id)
        if movement is None or not corresponde_resumen(movement.created_at, desde):
            return
        if not _recompute_movement_resumen(db, doc, movement):
            return
    mark_movement_content_updated(db, movement_id)


def _recompute_movement_resumen(db, doc: Document, movement) -> bool:
    """Rebuild the movement's rule-based summary from its documents' text (S7, S9).

    Returns whether the stored value changed.
    """
    from app.models.document import Document as DocumentModel
    from app.services.resumen_movimiento import resumir

    movement_id = movement.id
    # Same order as the feed's ``texto``: the movement's documents by id, so the
    # main document's sumilla wins over an annex that arrives later.
    others = (
        db.query(DocumentModel)
        .filter(
            DocumentModel.movement_id == movement_id,
            DocumentModel.id != doc.id,
            DocumentModel.status == "stored",
            DocumentModel.texto.isnot(None),
        )
        .all()
    )
    texts = [
        d.texto for d in sorted([*others, doc], key=lambda d: d.id) if d.texto and d.texto.strip()
    ]
    nuevo = resumir(
        movement.procedure, movement.description, movement.folio, movement.stage,
        "\n\n".join(texts) or None,
    )
    if nuevo == movement.resumen:
        return False
    movement.resumen = nuevo
    return True


def _mark_failed_after_error(db, doc: "Document", doc_id) -> None:
    """Roll back, then persist ``status="failed"`` without masking the cause.

    The rollback must come first: if the failure happened in ``db.commit()`` the
    session needs a rollback and the failure-state commit would otherwise raise
    PendingRollbackError. Any error here is logged and swallowed so one broken
    document never aborts the loop.
    """
    try:
        db.rollback()
        doc.status = "failed"
        doc.failed_at = datetime.utcnow()
        db.commit()
    except Exception:  # noqa: BLE001 — failure isolation
        logger.warning(
            "DocumentDownloader: could not record failed status for doc %s",
            doc_id,
            exc_info=True,
        )


class AsyncSleepLimiter:
    """Minimal rate limiter that always yields control via asyncio.sleep.

    FIX 7: ``asyncio.sleep(0)`` is called even when *delay* is zero so that
    the event loop always gets a chance to run other tasks (no tight loops).

    FIX 8: renamed from ``_AsyncSleepLimiter`` (public name — imported across
    module boundaries from sync_service).
    """

    def __init__(self, delay: float = 0.0) -> None:
        self._delay = delay

    async def wait(self) -> None:
        import asyncio
        await asyncio.sleep(self._delay)  # FIX 7: always yield, even when delay=0
