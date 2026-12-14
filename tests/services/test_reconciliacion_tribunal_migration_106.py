"""Migration 106 (S6: drift counter and recorded rows on the reconciliation counters). No real DB."""
import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

_VERSIONS = Path(__file__).parent.parent.parent / "alembic/versions"


def _load(prefix: str):
    path = next(_VERSIONS.glob(f"{prefix}_*.py"), None)
    assert path is not None, f"migration {prefix} missing"
    spec = importlib.util.spec_from_file_location(f"migration_{prefix}", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _at_105(conn) -> None:
    with Operations.context(MigrationContext.configure(conn)):
        _load("105").upgrade()
    conn.execute(sa.text(
        "INSERT INTO reconciliacion_conteos (case_id, modo, movimientos, updated_at) "
        "VALUES (7, 'dry_run', 3, '2026-12-14 10:00:00')"
    ))


def _columns(conn) -> set:
    return {c["name"] for c in sa.inspect(conn).get_columns("reconciliacion_conteos")}


def test_chain():
    mod = _load("106")
    assert mod.revision == "106" and mod.down_revision == "105"


def test_up_adds_deriva_and_rows_keeping_existing_counters():
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        _at_105(conn)
        with Operations.context(MigrationContext.configure(conn)):
            _load("106").upgrade()
        assert {"movimientos_deriva", "filas"} <= _columns(conn)
        row = conn.execute(sa.text(
            "SELECT case_id, movimientos, movimientos_deriva, filas FROM reconciliacion_conteos"
        )).one()
        assert tuple(row) == (7, 3, 0, None)


def test_down_drops_only_the_new_columns():
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        _at_105(conn)
        before = _columns(conn)
        with Operations.context(MigrationContext.configure(conn)):
            mod = _load("106")
            mod.upgrade()
            mod.downgrade()
        assert _columns(conn) == before
        assert conn.execute(sa.text("SELECT movimientos FROM reconciliacion_conteos")).scalar() == 3
