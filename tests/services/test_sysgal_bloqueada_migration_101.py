"""Migration 101 (S9: sysgal_causas.bloqueada / motivo_bloqueo). No real DB."""
import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

_PATH = next((Path(__file__).parent.parent.parent / "alembic/versions").glob("101_*.py"), None)


def _load():
    assert _PATH is not None, "migration 101 missing"
    spec = importlib.util.spec_from_file_location("migration_101", _PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _base(conn):
    conn.execute(sa.text("CREATE TABLE sysgal_causas (id INTEGER PRIMARY KEY, sysgal_id INTEGER, estado VARCHAR(50))"))
    conn.execute(sa.text("INSERT INTO sysgal_causas (sysgal_id, estado) VALUES (7, 'activa')"))


def test_chain():
    mod = _load()
    assert mod.revision == "101" and mod.down_revision == "100"


def test_up_adds_bloqueada_false_by_default_and_a_nullable_motivo():
    mod = _load()
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        _base(conn)
        with Operations.context(MigrationContext.configure(conn)):
            mod.upgrade()
        cols = {c["name"]: c for c in sa.inspect(conn).get_columns("sysgal_causas")}
        assert cols["bloqueada"]["nullable"] is False
        assert cols["motivo_bloqueo"]["nullable"] is True
        row = conn.execute(sa.text("SELECT sysgal_id, bloqueada, motivo_bloqueo FROM sysgal_causas")).one()
        assert (row[0], bool(row[1]), row[2]) == (7, False, None)


def test_down_drops_only_the_new_columns():
    mod = _load()
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        _base(conn)
        with Operations.context(MigrationContext.configure(conn)):
            mod.upgrade()
            mod.downgrade()
        assert {c["name"] for c in sa.inspect(conn).get_columns("sysgal_causas")} == {"id", "sysgal_id", "estado"}


def test_model_matches_the_migration():
    from app.models.sysgal_causa import SysgalCausa

    cols = SysgalCausa.__table__.c
    assert cols.bloqueada.nullable is False and cols.bloqueada.server_default is not None
    assert cols.motivo_bloqueo.nullable is True
