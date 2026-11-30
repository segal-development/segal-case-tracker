"""Migration 097 (structured demand viewer columns). No real DB."""
import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

_PATH = next((Path(__file__).parent.parent.parent / "alembic/versions").glob("097_*.py"), None)
NEW = {"procedimiento", "materia", "documento_codigo", "petitorio", "vista_at"}


def _load():
    spec = importlib.util.spec_from_file_location("migration_097", _PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _base(conn):
    conn.execute(sa.text("CREATE TABLE pjud_demandas_publicas (id INTEGER PRIMARY KEY, rol VARCHAR(64))"))
    conn.execute(sa.text("INSERT INTO pjud_demandas_publicas (rol) VALUES ('C-1-2026')"))


def test_migration_chain():
    mod = _load()
    assert mod.revision == "097" and mod.down_revision == "096"


def test_up_adds_nullable_contract_columns_and_keeps_rows():
    mod = _load()
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        _base(conn)
        with Operations.context(MigrationContext.configure(conn)):
            mod.upgrade()
        cols = {c["name"]: c for c in sa.inspect(conn).get_columns("pjud_demandas_publicas")}
        assert set(cols) >= NEW
        assert all(cols[n]["nullable"] for n in NEW)
        row = conn.execute(sa.text("SELECT rol, vista_at, petitorio FROM pjud_demandas_publicas")).one()
        assert tuple(row) == ("C-1-2026", None, None)


def test_down_drops_only_the_new_columns():
    mod = _load()
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        _base(conn)
        with Operations.context(MigrationContext.configure(conn)):
            mod.upgrade()
            mod.downgrade()
        cols = {c["name"] for c in sa.inspect(conn).get_columns("pjud_demandas_publicas")}
        assert cols == {"id", "rol"}
