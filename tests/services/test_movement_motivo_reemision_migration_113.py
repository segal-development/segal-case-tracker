"""Migration 113 (S11.1): ``movements.motivo_reemision``, nullable String(20), no backfill.
No real DB."""
import importlib.util
from datetime import datetime
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

_PATH = next((Path(__file__).parent.parent.parent / "alembic/versions").glob("113_*.py"), None)


def _load():
    assert _PATH is not None, "migration 113 missing"
    spec = importlib.util.spec_from_file_location("migration_113", _PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _movements_db():
    conn = sa.create_engine("sqlite://").connect()
    trans = conn.begin()
    conn.execute(sa.text("CREATE TABLE movements (id INTEGER PRIMARY KEY, created_at DATETIME)"))
    conn.execute(sa.text("INSERT INTO movements (id, created_at) VALUES (1, :at)"), {"at": datetime(2026, 12, 20)})
    return conn, trans


def _columns(conn):
    return {c["name"]: c for c in sa.inspect(conn).get_columns("movements")}


def test_chain():
    mod = _load()
    assert mod.revision == "113" and mod.down_revision == "112"


def test_upgrade_adds_nullable_column_and_existing_rows_stay_null():
    mod = _load()
    conn, trans = _movements_db()
    with Operations.context(MigrationContext.configure(conn)):
        mod.upgrade()

    column = _columns(conn)["motivo_reemision"]
    assert column["nullable"] is True
    assert isinstance(column["type"], sa.String) and column["type"].length == 20
    assert conn.execute(sa.text("SELECT motivo_reemision FROM movements")).scalars().all() == [None]
    trans.rollback()


def test_downgrade_drops_the_column():
    mod = _load()
    conn, trans = _movements_db()
    with Operations.context(MigrationContext.configure(conn)):
        mod.upgrade()
        mod.downgrade()

    assert "motivo_reemision" not in _columns(conn)
    trans.rollback()
