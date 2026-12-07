"""Station save path stores the structured fields of the demand viewer."""
from pathlib import Path

import pytest

from app.models.demanda_publica import DemandaPublica
from app.services import pjud_busqueda_fecha as svc
from tests.services.test_pjud_busqueda_fecha import D, H, HOY, FakeDriver, _busq, _text  # noqa: F401

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "pjud_publico"


@pytest.mark.asyncio
async def test_stores_procedimiento_materia_codigo_petitorio_and_clean_text(db, monkeypatch):
    texto = (FIX / "demanda_texto_completo.txt").read_text(encoding="utf-8")
    monkeypatch.setattr(svc, "extraer_texto_pdf", lambda data: texto)
    b = _busq(db)
    await svc.procesar_busqueda(db, FakeDriver(), b, hoy=HOY)
    await svc.completar_pendientes(db, FakeDriver(), hoy=HOY)  # S3.2: the PDF is read by the backfill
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
    await svc.procesar_busqueda(db, FakeDriver(), b, hoy=HOY)
    d = db.query(DemandaPublica).filter_by(rol="C-1002-2026").one()
    # S3.2: modal only during the search, so nothing derived from the PDF yet
    assert d.texto_demanda is None and d.materia is None and d.documento_codigo is None
    assert d.petitorio is None and d.procedimiento == "Ejecutivo Obligación de Dar"
    await svc.completar_pendientes(db, FakeDriver(), hoy=HOY)
    db.refresh(d)
    assert d.texto_demanda == "" and d.materia is None and d.documento_codigo is None  # "" = read, empty
    assert d.petitorio == [] and d.procedimiento == "Ejecutivo Obligación de Dar"
