"""Migration 111 (S8.1): ``movements.es_historial`` plus its backfill. No real DB.

Backfill: true for rows created at/after the ``sysgal_feed_desde`` activation (Chile
time) in a case whose first movement was created at/after it; false otherwise, and
false everywhere when the setting is unset.
"""
import importlib.util
from datetime import datetime
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

_PATH = next((Path(__file__).parent.parent.parent / "alembic/versions").glob("111_*.py"), None)

# 2026-12-01 00:00 in Chile (summer time, UTC-3) is 03:00 UTC.
ACTIVATION_UTC = datetime(2026, 12, 1, 3, 0, 0)
# Typed like the app's column, so SQLite stores the same text the ORM would.
_MOVEMENTS = sa.table(
    "movements",
    sa.column("id", sa.Integer),
    sa.column("case_id", sa.Integer),
    sa.column("created_at", sa.DateTime),
)


def _load():
    assert _PATH is not None, "migration 111 missing"
    spec = importlib.util.spec_from_file_location("migration_111", _PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _base(conn, setting):
    conn.execute(sa.text(
        "CREATE TABLE app_text_settings (id INTEGER PRIMARY KEY, key VARCHAR(64), value TEXT)"
    ))
    conn.execute(sa.text(
        "CREATE TABLE movements (id INTEGER PRIMARY KEY, case_id INTEGER, created_at DATETIME)"
    ))
    if setting is not None:
        conn.execute(
            sa.text("INSERT INTO app_text_settings (key, value) VALUES ('sysgal_feed_desde', :v)"),
            {"v": setting},
        )
    rows = [
        # case 1: existed before the activation -> its later rows are new movements
        (1, 1, datetime(2026, 11, 20, 10, 0, 0)),
        (2, 1, datetime(2026, 12, 5, 10, 0, 0)),
        # case 2: first movement exactly at the activation -> history of a newer case
        (3, 2, ACTIVATION_UTC),
        (4, 2, datetime(2026, 12, 10, 10, 0, 0)),
        # case 3: first movement 1 s before the activation (Chile midnight) -> not history
        (5, 3, datetime(2026, 12, 1, 2, 59, 59)),
        (6, 3, datetime(2026, 12, 2, 10, 0, 0)),
    ]
    conn.execute(
        _MOVEMENTS.insert(),
        [{"id": i, "case_id": c, "created_at": t} for i, c, t in rows],
    )


def _upgrade(setting):
    mod = _load()
    engine = sa.create_engine("sqlite://")
    conn = engine.connect()
    trans = conn.begin()
    _base(conn, setting)
    with Operations.context(MigrationContext.configure(conn)):
        mod.upgrade()
    return mod, conn, trans


def _flags(conn):
    rows = conn.execute(sa.text("SELECT id, es_historial FROM movements ORDER BY id")).all()
    return {row_id: bool(flag) for row_id, flag in rows}


def test_chain():
    mod = _load()
    assert mod.revision == "111" and mod.down_revision == "110"


def test_column_is_not_null_boolean_defaulting_to_false():
    _mod, conn, trans = _upgrade(None)
    cols = {c["name"]: c for c in sa.inspect(conn).get_columns("movements")}
    assert not cols["es_historial"]["nullable"]
    assert isinstance(cols["es_historial"]["type"], sa.Boolean)
    conn.execute(sa.text("INSERT INTO movements (id, case_id, created_at) VALUES (9, 9, NULL)"))
    assert _flags(conn)[9] is False
    trans.rollback()


@pytest.mark.parametrize("setting", ["2026-12-01", "2026-12-01T00:00:00"])
def test_backfill_marks_rows_of_cases_whose_first_movement_is_after_activation(setting):
    _mod, conn, trans = _upgrade(setting)
    assert _flags(conn) == {1: False, 2: False, 3: True, 4: True, 5: False, 6: False}
    trans.rollback()


@pytest.mark.parametrize("setting", [None, "", "no-es-fecha"])
def test_unset_or_invalid_setting_backfills_nothing(setting):
    _mod, conn, trans = _upgrade(setting)
    assert set(_flags(conn).values()) == {False}
    trans.rollback()


def test_down_drops_only_the_new_column():
    mod, conn, trans = _upgrade("2026-12-01")
    with Operations.context(MigrationContext.configure(conn)):
        mod.downgrade()
    assert {c["name"] for c in sa.inspect(conn).get_columns("movements")} == {
        "id", "case_id", "created_at"
    }
    assert conn.execute(sa.text("SELECT count(*) FROM movements")).scalar() == 6
    trans.rollback()
