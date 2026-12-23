"""Movement model - Case movements/actuaciones."""

from datetime import datetime
from sqlalchemy import Boolean, Column, Integer, String, DateTime, ForeignKey, Text, false

from sqlalchemy.orm import relationship

from app.core.database import Base


class Movement(Base):
    """Case movement/actuacion from PJUD."""
    
    __tablename__ = "movements"
    
    id = Column(Integer, primary_key=True, index=True)
    case_id = Column(Integer, ForeignKey("cases.id"), nullable=False)
    
    # Movement details from PJUD
    stage = Column(String(255), nullable=True)  # Etapa
    procedure = Column(String(255), nullable=True)  # Tramite
    description = Column(Text, nullable=False)  # Descripcion
    folio = Column(String(50), nullable=True)  # Folio
    
    # Document link if available
    document_url = Column(String(1024), nullable=True)
    # Slice 1 bug fix: primary document JWT, denormalized for quick access.
    # Was silently dropped after parsing; now persisted in sync flow.
    document_token = Column(Text, nullable=True)
    
    # PJUD specific
    pjud_movement_id = Column(String(100), nullable=True)
    
    # Timestamps
    movement_date = Column(DateTime, nullable=False)  # Fecha del movimiento
    created_at = Column(DateTime, default=datetime.utcnow, index=True)  # When detected
    # Last time the movement's DERIVED content changed (today: its document text
    # arrived; later also its AI summary). NULL until then. The Sysgal feed's
    # opt-in ``cursor=actualizado`` orders by coalesce(actualizado_at, created_at),
    # so the item reappears once per change (migration 109). Set it only through
    # ``mark_movement_content_updated``.
    actualizado_at = Column(DateTime, nullable=True, index=True)
    # Rule-based Spanish summary for the Sysgal feed (S7, app/services/resumen_movimiento.py).
    # NULL when not computed: movements stored before ``sysgal_feed_desde`` or with the
    # setting unset. Prefix-only on insert, recomputed when the document text arrives.
    resumen = Column(Text, nullable=True)
    # S8.1: inserted while loading the case's HISTORY (its first load, or the silent
    # initial load), not detected as new. Set once at insert by
    # ``SyncService._upsert_movement``; the Sysgal feed's ``cursor=actualizado``
    # excludes these rows (migration 111).
    es_historial = Column(Boolean, nullable=False, default=False, server_default=false())
    # S11: why the movement was last re-emitted to the Sysgal feed: "gana_causa" or
    # "pierde_causa" (its case gained / lost the Sysgal causa link), NULL on the first
    # emission and after any other re-emission. Served as stored (migration 113). Set
    # it only through ``mark_movement_content_updated``.
    motivo_reemision = Column(String(20), nullable=True)
    
    # Relationships
    case = relationship("Case", back_populates="movements")


MOTIVO_GANA_CAUSA = "gana_causa"
MOTIVO_PIERDE_CAUSA = "pierde_causa"


def mark_movement_content_updated(db, movement_id: int, motivo_reemision: str | None = None) -> None:
    """Record that a movement's derived content (text, summary, causa link...) changed.

    Moves ``Movement.actualizado_at`` to now (naive UTC) so the Sysgal feed
    (``cursor=actualizado``) serves the movement once more, and stores why in
    ``motivo_reemision`` in the same UPDATE. Only the causas sync passes a reason
    (S10/S11); every other re-emission (late text, recomputed resumen) resets it
    to NULL (S11.3). Does not commit: the caller owns the transaction.
    """
    db.query(Movement).filter(Movement.id == movement_id).update(
        {Movement.actualizado_at: datetime.utcnow(), Movement.motivo_reemision: motivo_reemision},
        synchronize_session=False,
    )
