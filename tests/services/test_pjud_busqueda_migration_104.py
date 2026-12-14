"""Migration 104 (S30.4: backoff of the automatic PDF queue). No real DB."""
import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

_PATH = next((Path(__file__).parent.parent.parent / "alembic/versions").glob("104_*.py"), None)


def _load():
    assert _PATH is not None, "migration 104 missing"
    spec = importlib.util.spec_from_file_location("migration_104", _PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _base(conn):
    conn.execute(sa.text("CREATE TABLE pjud_demandas_publicas (id INTEGER PRIMARY KEY, rol VARCHAR(64))"))
    conn.execute(sa.text("INSERT INTO pjud_demandas_publicas (rol) VALUES ('C-1-2026'), ('C-2-2026')"))


def test_chain():
    mod = _load()
    assert mod.revision == "104" and mod.down_revision == "103"


def test_up_adds_attempts_zero_and_a_nullable_retry_time_on_existing_rows():
    mod = _load()
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        _base(conn)
        with Operations.context(MigrationContext.configure(conn)):
            mod.upgrade()
        cols = {c["name"]: c for c in sa.inspect(conn).get_columns("pjud_demandas_publicas")}
        assert not cols["pdf_intentos"]["nullable"] and isinstance(cols["pdf_intentos"]["type"], sa.Integer)
        assert cols["pdf_reintento_at"]["nullable"] and isinstance(cols["pdf_reintento_at"]["type"], sa.DateTime)
        rows = conn.execute(sa.text("SELECT pdf_intentos, pdf_reintento_at FROM pjud_demandas_publicas")).all()
        assert [tuple(r) for r in rows] == [(0, None), (0, None)]


def test_down_drops_only_the_new_columns():
    mod = _load()
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        _base(conn)
        with Operations.context(MigrationContext.configure(conn)):
            mod.upgrade()
            mod.downgrade()
        assert {c["name"] for c in sa.inspect(conn).get_columns("pjud_demandas_publicas")} == {"id", "rol"}
        assert conn.execute(sa.text("SELECT count(*) FROM pjud_demandas_publicas")).scalar() == 2
