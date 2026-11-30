"""Migration 096 (revision cache of the public date search). No real DB."""
import importlib.util
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

_PATH = next((Path(__file__).parent.parent.parent / "alembic/versions").glob("096_*.py"), None)
TABLES = ("pjud_tribunal_dia_revisado", "pjud_causas_revisadas")


def _load():
    spec = importlib.util.spec_from_file_location("migration_096", _PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _up(conn, mod):
    with Operations.context(MigrationContext.configure(conn)):
        mod.upgrade()


def test_migration_chain():
    mod = _load()
    assert mod.revision == "096" and mod.down_revision == "095"


def test_up_creates_tables_with_contract_columns():
    mod = _load()
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        _up(conn, mod)
        insp = sa.inspect(conn)
        cols = lambda t: {c["name"] for c in insp.get_columns(t)}  # noqa: E731
        assert cols("pjud_tribunal_dia_revisado") >= {"id", "tribunal_value", "fecha", "revisado_at"}
        assert cols("pjud_causas_revisadas") >= {
            "id", "rol", "tribunal", "tiene_abogado", "revisada_at", "demanda_id",
        }


def test_only_fk_is_demanda_and_none_to_cases():
    mod = _load()
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        _up(conn, mod)
        insp = sa.inspect(conn)
        assert insp.get_foreign_keys("pjud_tribunal_dia_revisado") == []
        fks = insp.get_foreign_keys("pjud_causas_revisadas")
        assert [f["referred_table"] for f in fks] == ["pjud_demandas_publicas"]
        assert next(c for c in insp.get_columns("pjud_causas_revisadas") if c["name"] == "demanda_id")["nullable"]


def test_up_enforces_unique_pairs():
    mod = _load()
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        _up(conn, mod)
        dia = "INSERT INTO pjud_tribunal_dia_revisado (tribunal_value, fecha, revisado_at) VALUES ('259','2026-11-01','2026-11-30')"
        conn.execute(sa.text(dia))
        with pytest.raises(sa.exc.IntegrityError):
            conn.execute(sa.text(dia))
    with engine.begin() as conn:
        rev = (
            "INSERT INTO pjud_causas_revisadas (rol, tribunal, tiene_abogado, revisada_at) "
            "VALUES ('C-1-2026','1º','0','2026-11-30')"
        )
        conn.execute(sa.text(rev))
        with pytest.raises(sa.exc.IntegrityError):
            conn.execute(sa.text(rev))


def test_down_drops_both_tables():
    mod = _load()
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        _up(conn, mod)
        with Operations.context(MigrationContext.configure(conn)):
            mod.downgrade()
        names = sa.inspect(conn).get_table_names()
        assert not any(t in names for t in TABLES)
