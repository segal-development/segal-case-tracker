"""Migration 102 (S28: estado_confirmacion + search priorities). No real DB."""
import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

_PATH = next((Path(__file__).parent.parent.parent / "alembic/versions").glob("102_*.py"), None)


def _load():
    assert _PATH is not None, "migration 102 missing"
    spec = importlib.util.spec_from_file_location("migration_102", _PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _base(conn):
    conn.execute(sa.text("CREATE TABLE pjud_demandas_publicas (id INTEGER PRIMARY KEY, rol VARCHAR(64))"))
    conn.execute(sa.text("CREATE TABLE pjud_busquedas (id INTEGER PRIMARY KEY, estado VARCHAR(16))"))
    conn.execute(sa.text("INSERT INTO pjud_demandas_publicas (rol) VALUES ('C-1-2026'), ('C-2-2026')"))
    conn.execute(sa.text("INSERT INTO pjud_busquedas (estado) VALUES ('lista')"))


def _up(conn, mod):
    with Operations.context(MigrationContext.configure(conn)):
        mod.upgrade()


def test_chain():
    mod = _load()
    assert mod.revision == "102" and mod.down_revision == "101"


def test_up_marks_every_existing_row_confirmada_sin_abogado():
    mod = _load()
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        _base(conn)
        _up(conn, mod)
        cols = {c["name"]: c for c in sa.inspect(conn).get_columns("pjud_demandas_publicas")}
        assert not cols["estado_confirmacion"]["nullable"]
        rows = conn.execute(sa.text("SELECT estado_confirmacion FROM pjud_demandas_publicas")).all()
        assert [r[0] for r in rows] == ["confirmada_sin_abogado", "confirmada_sin_abogado"]
        idx = {i["name"] for i in sa.inspect(conn).get_indexes("pjud_demandas_publicas")}
        assert "ix_pjud_demandas_publicas_estado_confirmacion" in idx


def test_up_adds_nullable_priority_lists_to_the_searches():
    mod = _load()
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        _base(conn)
        _up(conn, mod)
        cols = {c["name"]: c for c in sa.inspect(conn).get_columns("pjud_busquedas")}
        assert cols["prioridad_tribunales"]["nullable"] and cols["prioridad_demandantes"]["nullable"]
        assert conn.execute(sa.text("SELECT prioridad_tribunales, prioridad_demandantes FROM pjud_busquedas")).one() == (None, None)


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
