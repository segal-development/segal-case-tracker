"""Station save path stores the structured fields of the demand viewer."""
from pathlib import Path

import pytest

from app.models.demanda_publica import DemandaPublica
from app.services import pjud_busqueda_fecha as svc
from tests.services.test_pjud_busqueda_fecha import (  # noqa: F401
    HOY,
    D,
    FakeDriver,
    H,
    _busq,
    _proc_con_pdf,
    _text,
    almacen_en_memoria,
)

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "pjud_publico"


@pytest.mark.asyncio
async def test_stores_procedimiento_materia_codigo_petitorio_and_clean_text(db, monkeypatch):
    texto = (FIX / "demanda_texto_completo.txt").read_text(encoding="utf-8")
    monkeypatch.setattr(svc, "extraer_texto_pdf", lambda data: texto)
    b = _busq(db)
    await _proc_con_pdf(db, FakeDriver(), b)  # S29.3: listing + requested PDFs read after their modal
    d = db.query(DemandaPublica).filter_by(rol="C-1002-2026").one()
    assert d.procedimiento == "Ejecutivo Obligación de Dar"
    assert d.materia == "Cobro de pagaré"
    assert d.documento_codigo == "DOC-2026-0001"
    assert [i["titulo"] for i in d.petitorio][:2] == ["EN LO PRINCIPAL", "PRIMER OTROSÍ"]
    assert "Recuerda que te puedes comunicar" not in d.texto_demanda
    assert d.vista_at is None


@pytest.mark.asyncio
async def test_without_text_the_structured_fields_are_empty(db, monkeypatch):
    monkeypatch.setattr(svc, "extraer_texto_pdf", lambda data: "")
    b = _busq(db)
    await _proc_con_pdf(db, FakeDriver(), b)  # S29.3: listing + requested PDFs read after their modal
    d = db.query(DemandaPublica).filter_by(rol="C-1002-2026").one()
    # a requested PDF with no text gives "" (read, empty) and is still stored
    assert d.pdf_storage_key == f"demandas-publicas/{d.id}.pdf"
    assert d.texto_demanda == "" and d.materia is None and d.documento_codigo is None  # "" = read, empty
    assert d.petitorio == [] and d.procedimiento == "Ejecutivo Obligación de Dar"
