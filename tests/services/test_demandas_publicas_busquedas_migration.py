"""Migration 095 (on-request public searches + tribunal catalogue). No real DB."""
import importlib.util
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

_PATH = next((Path(__file__).parent.parent.parent / "alembic/versions").glob("095_*.py"), None)
TABLES = ("pjud_busquedas", "pjud_busqueda_demandas", "pjud_tribunales_publicos")


def _load():
    spec = importlib.util.spec_from_file_location("migration_095", _PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _up(conn, mod):
    with Operations.context(MigrationContext.configure(conn)):
        mod.upgrade()


def test_migration_chain():
    mod = _load()
    assert mod.revision == "095" and mod.down_revision == "094"


def test_up_creates_tables_with_contract_columns():
    mod = _load()
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        _up(conn, mod)
        insp = sa.inspect(conn)
        for t in TABLES:
            assert t in insp.get_table_names()
        cols = lambda t: {c["name"] for c in insp.get_columns(t)}  # noqa: E731
        assert cols("pjud_busquedas") >= {
            "id", "desde", "hasta", "tribunales", "estado", "tribunales_total",
            "tribunales_revisados", "encontradas", "guardadas", "ultimo_error",
            "creada_at", "iniciada_at", "terminada_at",
        }
        assert cols("pjud_busqueda_demandas") >= {"busqueda_id", "demanda_id"}
        assert cols("pjud_tribunales_publicos") >= {"id", "value", "nombre", "actualizado_at"}


def test_busqueda_demandas_has_no_fk_to_cases():
    mod = _load()
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        _up(conn, mod)
        for t in TABLES:
            for fk in sa.inspect(conn).get_foreign_keys(t):
                assert fk["referred_table"] != "cases"


def test_up_enforces_unique_constraints():
    mod = _load()
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        _up(conn, mod)
        link = "INSERT INTO pjud_busqueda_demandas (busqueda_id, demanda_id) VALUES (1, 2)"
        conn.execute(sa.text(link))
        with pytest.raises(sa.exc.IntegrityError):
            conn.execute(sa.text(link))
    with engine.begin() as conn:
        trib = "INSERT INTO pjud_tribunales_publicos (value, nombre, actualizado_at) VALUES ('259','1º','2026-01-01')"
        conn.execute(sa.text(trib))
        with pytest.raises(sa.exc.IntegrityError):
            conn.execute(sa.text(trib))


def test_down_drops_all_tables():
    mod = _load()
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        _up(conn, mod)
        with Operations.context(MigrationContext.configure(conn)):
            mod.downgrade()
        names = sa.inspect(conn).get_table_names()
        assert not any(t in names for t in TABLES)
