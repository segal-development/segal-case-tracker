"""Migration 098 (robust searches: failed tribunals + pause). No real DB."""
import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

_PATH = next((Path(__file__).parent.parent.parent / "alembic/versions").glob("098_*.py"), None)
NEW = {"tribunales_fallidos_detalle", "tribunales_fallidos", "pausa_hasta"}


def _load():
    spec = importlib.util.spec_from_file_location("migration_098", _PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _base(conn):
    conn.execute(sa.text("CREATE TABLE pjud_busquedas (id INTEGER PRIMARY KEY, estado VARCHAR(16))"))
    conn.execute(sa.text("INSERT INTO pjud_busquedas (estado) VALUES ('lista')"))


def test_migration_chain():
    mod = _load()
    assert mod.revision == "098" and mod.down_revision == "097"


def test_up_adds_columns_with_zero_default_and_keeps_rows():
    mod = _load()
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        _base(conn)
        with Operations.context(MigrationContext.configure(conn)):
            mod.upgrade()
        cols = {c["name"]: c for c in sa.inspect(conn).get_columns("pjud_busquedas")}
        assert set(cols) >= NEW
        assert cols["tribunales_fallidos"]["nullable"] is False
        assert cols["pausa_hasta"]["nullable"] and cols["tribunales_fallidos_detalle"]["nullable"]
        row = conn.execute(sa.text("SELECT estado, tribunales_fallidos, pausa_hasta FROM pjud_busquedas")).one()
        assert tuple(row) == ("lista", 0, None)


def test_down_drops_only_the_new_columns():
    mod = _load()
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        _base(conn)
        with Operations.context(MigrationContext.configure(conn)):
            mod.upgrade()
            mod.downgrade()
        assert {c["name"] for c in sa.inspect(conn).get_columns("pjud_busquedas")} == {"id", "estado"}


def test_097_is_the_only_head_before_098():
    versions = _PATH.parent
    downs = {}
    for f in versions.glob("*.py"):
        txt = f.read_text()
        if "down_revision" in txt and f.name[0].isdigit():
            downs[f.name] = txt
    assert sum('down_revision: Union[str, None] = "097"' in t for t in downs.values()) == 1
