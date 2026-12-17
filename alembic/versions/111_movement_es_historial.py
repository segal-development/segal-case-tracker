"""movements.es_historial: history rows the Sysgal feed must not deliver as new (S8)

Boolean, NOT NULL, default false. ``SyncService.sync_movements`` sets it at insert
for a case's first load and for the silent initial load. The feed's
``cursor=actualizado`` excludes those rows.

Backfill: with the ``sysgal_feed_desde`` activation set (app_text_settings, ISO
date/datetime in Chile time), rows created at/after it in a case whose FIRST
movement was created at/after it are history (cases first seen after the
activation, e.g. incorporated from Sysgal). Everything else stays false; nothing
is backfilled when the setting is unset or unparsable.

Revision ID: 111
Revises: 110
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "111"
down_revision: str | None = "110"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_movements = sa.table(
    "movements",
    sa.column("case_id", sa.Integer),
    sa.column("created_at", sa.DateTime),
    sa.column("es_historial", sa.Boolean),
)
_settings = sa.table("app_text_settings", sa.column("key", sa.String), sa.column("value", sa.Text))


def upgrade() -> None:
    with op.batch_alter_table("movements") as batch:
        batch.add_column(
            sa.Column("es_historial", sa.Boolean(), nullable=False, server_default=sa.false())
        )

    # Same parsing as the running app (bare date = Chile midnight -> naive UTC).
    from app.services.app_settings import KEY_SYSGAL_FEED_DESDE, parse_feed_desde

    conn = op.get_bind()
    raw = conn.execute(
        sa.select(_settings.c.value).where(_settings.c.key == KEY_SYSGAL_FEED_DESDE)
    ).scalar()
    desde = parse_feed_desde(raw)
    if desde is None:
        return
    cases_first_seen_after = (
        sa.select(_movements.c.case_id)
        .group_by(_movements.c.case_id)
        .having(sa.func.min(_movements.c.created_at) >= desde)
    )
    conn.execute(
        _movements.update()
        .where(
            _movements.c.created_at >= desde,
            _movements.c.case_id.in_(cases_first_seen_after),
        )
        .values(es_historial=sa.true())
    )


def downgrade() -> None:
    with op.batch_alter_table("movements") as batch:
        batch.drop_column("es_historial")
