"""movements.es_historial: backfill the 30-day rule (S8.4)

A movement first seen at/after the ``sysgal_feed_desde`` activation but dated more
than 30 days before it was detected is history, not news, for the Sysgal feed (the
running app applies the same rule at insert: ``SyncService.HISTORIAL_DIAS``).
Nothing is backfilled when the setting is unset or unparsable. The downgrade does
not unmark rows: the flag only narrows what the Sysgal feed delivers.

Revision ID: 112
Revises: 111
"""
from collections.abc import Sequence
from datetime import timedelta

import sqlalchemy as sa
from alembic import op

revision: str = "112"
down_revision: str | None = "111"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

HISTORIAL_DIAS = 30

_movements = sa.table(
    "movements",
    sa.column("id", sa.Integer),
    sa.column("created_at", sa.DateTime),
    sa.column("movement_date", sa.DateTime),
    sa.column("es_historial", sa.Boolean),
)
_settings = sa.table("app_text_settings", sa.column("key", sa.String), sa.column("value", sa.Text))


def upgrade() -> None:
    from app.services.app_settings import KEY_SYSGAL_FEED_DESDE, parse_feed_desde

    conn = op.get_bind()
    raw = conn.execute(
        sa.select(_settings.c.value).where(_settings.c.key == KEY_SYSGAL_FEED_DESDE)
    ).scalar()
    desde = parse_feed_desde(raw)
    if desde is None:
        return
    rows = conn.execute(
        sa.select(_movements.c.id, _movements.c.created_at, _movements.c.movement_date).where(
            _movements.c.created_at >= desde, _movements.c.es_historial.is_(False)
        )
    ).fetchall()
    # Per-row comparison in Python keeps the rule identical on SQLite and Postgres
    # (no dialect-specific interval arithmetic); the set is small (since activation).
    viejos = [r.id for r in rows if r.movement_date < r.created_at - timedelta(days=HISTORIAL_DIAS)]
    if viejos:
        conn.execute(
            _movements.update().where(_movements.c.id.in_(viejos)).values(es_historial=sa.true())
        )


def downgrade() -> None:
    pass
