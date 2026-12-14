"""Migration 105 (S5: reconciliation backup + per-case counters). No real DB."""
import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

_PATH = next((Path(__file__).parent.parent.parent / "alembic/versions").glob("105_*.py"), None)


def _load():
    assert _PATH is not None, "migration 105 missing"
    spec = importlib.util.spec_from_file_location("migration_105", _PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _base(conn):
    conn.execute(sa.text("CREATE TABLE cases (id INTEGER PRIMARY KEY, rol VARCHAR(64))"))
    conn.execute(sa.text("INSERT INTO cases (rol) VALUES ('C-1-2026')"))


def test_chain():
    mod = _load()
    assert mod.revision == "105" and mod.down_revision == "104"


def test_up_creates_both_tables_and_touches_no_data():
    mod = _load()
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        _base(conn)
        with Operations.context(MigrationContext.configure(conn)):
            mod.upgrade()
        insp = sa.inspect(conn)
        assert {c["name"] for c in insp.get_columns("reconciliacion_respaldos")} == {
            "id", "case_id", "tabla", "fila_id", "motivo", "datos", "created_at",
        }
        assert {c["name"] for c in insp.get_columns("reconciliacion_conteos")} == {
            "id", "case_id", "modo", "litigantes", "movimientos", "dependientes",
            "movimientos_retenidos", "movimientos_sin_verificar", "frenado", "motivo_freno", "updated_at",
        }
        unique = [i for i in insp.get_indexes("reconciliacion_conteos") if i["column_names"] == ["case_id"]]
        assert unique and unique[0]["unique"]
        assert conn.execute(sa.text("SELECT count(*) FROM cases")).scalar() == 1


def test_down_drops_only_the_new_tables():
    mod = _load()
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        _base(conn)
        with Operations.context(MigrationContext.configure(conn)):
            mod.upgrade()
            mod.downgrade()
        assert set(sa.inspect(conn).get_table_names()) == {"cases"}
