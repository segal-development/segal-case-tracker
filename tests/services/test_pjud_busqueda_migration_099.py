"""Migration 099 (S24: party RUTs, PJUD doc token, monto). No real DB."""
import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

_PATH = next((Path(__file__).parent.parent.parent / "alembic/versions").glob("099_*.py"), None)
NEW = {"partes_rut", "pjud_doc_token", "monto"}


def _load():
    assert _PATH is not None, "migration 099 missing"
    spec = importlib.util.spec_from_file_location("migration_099", _PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _base(conn):
    conn.execute(sa.text("CREATE TABLE pjud_demandas_publicas (id INTEGER PRIMARY KEY, rol VARCHAR(64))"))
    conn.execute(sa.text("INSERT INTO pjud_demandas_publicas (rol) VALUES ('C-1-2026')"))


def test_chain():
    mod = _load()
    assert mod.revision == "099" and mod.down_revision == "098"


def test_up_adds_nullable_columns_and_keeps_rows():
    mod = _load()
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        _base(conn)
        with Operations.context(MigrationContext.configure(conn)):
            mod.upgrade()
        cols = {c["name"]: c for c in sa.inspect(conn).get_columns("pjud_demandas_publicas")}
        assert set(cols) >= NEW and all(cols[n]["nullable"] for n in NEW)
        row = conn.execute(sa.text("SELECT rol, partes_rut, pjud_doc_token, monto FROM pjud_demandas_publicas")).one()
        assert tuple(row) == ("C-1-2026", None, None, None)


def test_down_drops_only_the_new_columns():
    mod = _load()
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        _base(conn)
        with Operations.context(MigrationContext.configure(conn)):
            mod.upgrade()
            mod.downgrade()
        assert {c["name"] for c in sa.inspect(conn).get_columns("pjud_demandas_publicas")} == {"id", "rol"}
