"""Migration 108 (S33.4 ZIP state per search; S33.3 PDFs of con_abogado causas). No real DB."""
import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

_PATH = next((Path(__file__).parent.parent.parent / "alembic/versions").glob("108_*.py"), None)
ZIP_COLS = {"zip_estado", "zip_generado_at", "zip_bytes", "zip_pdfs", "zip_storage_key"}


def _load():
    assert _PATH is not None, "migration 108 missing"
    spec = importlib.util.spec_from_file_location("migration_108", _PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _base(conn):
    conn.execute(sa.text(
        "CREATE TABLE pjud_demandas_publicas (id INTEGER PRIMARY KEY, rol VARCHAR(64), estado_confirmacion VARCHAR(32),"
        " pdf_storage_key TEXT, partes_rut JSON)"))
    conn.execute(sa.text("CREATE TABLE pjud_busquedas (id INTEGER PRIMARY KEY, estado VARCHAR(16))"))
    conn.execute(sa.text(
        "INSERT INTO pjud_demandas_publicas (rol, estado_confirmacion, pdf_storage_key, partes_rut) VALUES"
        " ('C-1-2026', 'con_abogado', '', '[]'),"  # discarded by L27: gets its PDF now (S33.3)
        " ('C-2-2026', 'confirmada_sin_abogado', '', '[{\"rol\": \"DDO.\"}]'),"  # unreadable: stays marked
        " ('C-3-2026', 'por_confirmar', '', '[]'),"  # no disponible: stays marked
        " ('C-4-2026', 'confirmada_sin_abogado', 'demandas-publicas/4.pdf', NULL)"))
    conn.execute(sa.text("INSERT INTO pjud_busquedas (estado) VALUES ('lista')"))


def _demandas(conn):
    return [tuple(r) for r in conn.execute(sa.text(
        "SELECT rol, pdf_storage_key, partes_rut FROM pjud_demandas_publicas ORDER BY id"))]


def test_chain():
    mod = _load()
    assert mod.revision == "108" and mod.down_revision == "107"


def test_up_adds_the_zip_state_and_reopens_the_pdf_of_discarded_con_abogado_rows():
    mod = _load()
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        _base(conn)
        with Operations.context(MigrationContext.configure(conn)):
            mod.upgrade()
        b = {c["name"]: c for c in sa.inspect(conn).get_columns("pjud_busquedas")}
        assert set(b) >= ZIP_COLS and all(b[c]["nullable"] for c in ZIP_COLS)
        assert isinstance(b["zip_generado_at"]["type"], sa.DateTime)
        assert isinstance(b["zip_bytes"]["type"], sa.BigInteger)
        assert isinstance(b["zip_pdfs"]["type"], sa.Integer)
        row = conn.execute(sa.text(
            "SELECT zip_estado, zip_generado_at, zip_bytes, zip_pdfs, zip_storage_key FROM pjud_busquedas")).one()
        assert tuple(row) == (None,) * 5
        assert _demandas(conn) == [
            ("C-1-2026", None, None),
            ("C-2-2026", "", '[{"rol": "DDO."}]'),
            ("C-3-2026", "", "[]"),
            ("C-4-2026", "demandas-publicas/4.pdf", None),
        ]


def test_down_drops_the_zip_state_and_marks_con_abogado_rows_without_a_pdf_again():
    mod = _load()
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        _base(conn)
        with Operations.context(MigrationContext.configure(conn)):
            mod.upgrade()
            mod.downgrade()
        assert {c["name"] for c in sa.inspect(conn).get_columns("pjud_busquedas")} == {"id", "estado"}
        assert _demandas(conn)[0] == ("C-1-2026", "", "[]")
        assert conn.execute(sa.text("SELECT count(*) FROM pjud_demandas_publicas")).scalar() == 4
