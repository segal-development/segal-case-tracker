"""Migration 107 (S32.3 explicit active search, S32.4 confirmation backoff). No real DB."""
import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

_PATH = next((Path(__file__).parent.parent.parent / "alembic/versions").glob("107_*.py"), None)


def _load():
    assert _PATH is not None, "migration 107 missing"
    spec = importlib.util.spec_from_file_location("migration_107", _PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _base(conn):
    conn.execute(sa.text("CREATE TABLE pjud_demandas_publicas (id INTEGER PRIMARY KEY, rol VARCHAR(64))"))
    conn.execute(sa.text("CREATE TABLE pjud_busquedas (id INTEGER PRIMARY KEY, estado VARCHAR(16))"))
    conn.execute(sa.text("INSERT INTO pjud_demandas_publicas (rol) VALUES ('C-1-2026'), ('C-2-2026')"))
    conn.execute(sa.text("INSERT INTO pjud_busquedas (estado) VALUES ('lista')"))


def test_chain():
    mod = _load()
    assert mod.revision == "107" and mod.down_revision == "106"


def test_up_adds_the_choice_and_the_confirmation_backoff_on_existing_rows():
    mod = _load()
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        _base(conn)
        with Operations.context(MigrationContext.configure(conn)):
            mod.upgrade()
        b = {c["name"]: c for c in sa.inspect(conn).get_columns("pjud_busquedas")}
        assert b["activa_elegida_at"]["nullable"] and isinstance(b["activa_elegida_at"]["type"], sa.DateTime)
        d = {c["name"]: c for c in sa.inspect(conn).get_columns("pjud_demandas_publicas")}
        assert not d["confirmacion_intentos"]["nullable"]
        assert isinstance(d["confirmacion_intentos"]["type"], sa.Integer)
        assert d["confirmacion_reintento_at"]["nullable"]
        assert isinstance(d["confirmacion_reintento_at"]["type"], sa.DateTime)
        rows = conn.execute(sa.text(
            "SELECT confirmacion_intentos, confirmacion_reintento_at FROM pjud_demandas_publicas")).all()
        assert [tuple(r) for r in rows] == [(0, None), (0, None)]
        assert conn.execute(sa.text("SELECT activa_elegida_at FROM pjud_busquedas")).scalar() is None


def test_down_drops_only_the_new_columns():
    mod = _load()
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        _base(conn)
        with Operations.context(MigrationContext.configure(conn)):
            mod.upgrade()
            mod.downgrade()
        assert {c["name"] for c in sa.inspect(conn).get_columns("pjud_demandas_publicas")} == {"id", "rol"}
        assert {c["name"] for c in sa.inspect(conn).get_columns("pjud_busquedas")} == {"id", "estado"}
        assert conn.execute(sa.text("SELECT count(*) FROM pjud_demandas_publicas")).scalar() == 2
