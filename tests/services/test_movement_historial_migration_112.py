"""Migration 112 (S8.4): backfill es_historial for late-appearing movements dated more than
30 days before detection, only among rows created at/after the ``sysgal_feed_desde``
activation. No real DB."""
import importlib.util
from datetime import datetime
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

_PATH = next((Path(__file__).parent.parent.parent / "alembic/versions").glob("112_*.py"), None)
_MOVEMENTS = sa.table(
    "movements",
    sa.column("id", sa.Integer),
    sa.column("created_at", sa.DateTime),
    sa.column("movement_date", sa.DateTime),
    sa.column("es_historial", sa.Boolean),
)


def _load():
    assert _PATH is not None, "migration 112 missing"
    spec = importlib.util.spec_from_file_location("migration_112", _PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _upgrade(setting):
    mod = _load()
    conn = sa.create_engine("sqlite://").connect()
    trans = conn.begin()
    conn.execute(sa.text("CREATE TABLE app_text_settings (id INTEGER PRIMARY KEY, key VARCHAR(64), value TEXT)"))
    conn.execute(sa.text(
        "CREATE TABLE movements (id INTEGER PRIMARY KEY, created_at DATETIME, movement_date DATETIME,"
        " es_historial BOOLEAN NOT NULL DEFAULT 0)"
    ))
    if setting is not None:
        conn.execute(
            sa.text("INSERT INTO app_text_settings (key, value) VALUES ('sysgal_feed_desde', :v)"),
            {"v": setting},
        )
    detectado = datetime(2026, 12, 17, 12, 0, 0)
    conn.execute(_MOVEMENTS.insert(), [
        # created after the activation, dated 45 days before detection -> history
        {"id": 1, "created_at": detectado, "movement_date": datetime(2026, 11, 2), "es_historial": False},
        # created after the activation, dated 29 days before -> still news
        {"id": 2, "created_at": detectado, "movement_date": datetime(2026, 11, 18), "es_historial": False},
        # created BEFORE the activation, old date -> untouched (the feed never served it)
        {"id": 3, "created_at": datetime(2026, 12, 10), "movement_date": datetime(2026, 1, 5), "es_historial": False},
        # already history -> stays history
        {"id": 4, "created_at": detectado, "movement_date": datetime(2026, 12, 15), "es_historial": True},
    ])
    with Operations.context(MigrationContext.configure(conn)):
        mod.upgrade()
    return conn, trans


def _flags(conn):
    return {i: bool(f) for i, f in conn.execute(sa.text("SELECT id, es_historial FROM movements ORDER BY id"))}


def test_chain():
    mod = _load()
    assert mod.revision == "112" and mod.down_revision == "111"


def test_marks_only_old_dated_rows_created_after_activation():
    conn, trans = _upgrade("2026-12-16T16:42:16")
    assert _flags(conn) == {1: True, 2: False, 3: False, 4: True}
    trans.rollback()


@pytest.mark.parametrize("setting", [None, "", "no-es-fecha"])
def test_unset_or_invalid_setting_changes_nothing(setting):
    conn, trans = _upgrade(setting)
    assert _flags(conn) == {1: False, 2: False, 3: False, 4: True}
    trans.rollback()
