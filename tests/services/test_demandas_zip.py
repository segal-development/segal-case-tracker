"""S33.4 ZIP per search, built on the API side from the stored PDFs (no PJUD, no real storage).

The ZIP holds every stored PDF of the search's C causas, named ``<ROL>_<TRIBUNAL>.pdf`` (sanitized to
[A-Za-z0-9_-], numeric suffix when repeated), plus ``listado.xlsx`` with the S33.2 sheet. It is
written to a temp file one PDF at a time (bounded memory) and stored privately; the search keeps its
state (preparando / lista / error), size, PDF count, date and storage key.
"""

import io
import zipfile
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
from openpyxl import load_workbook

from app.models.busqueda_publica import BusquedaPublica, BusquedaPublicaDemanda
from app.models.demanda_publica import CON_ABOGADO, CONFIRMADA, POR_CONFIRMAR, DemandaPublica
from app.services import demandas_zip as dz

AHORA = datetime(2026, 12, 15, 12, 0)
GRANDE = 200_000  # bigger than any file buffer: each PDF must reach the disk before the next is read


class Almacen:
    """In-memory storage that records what the builder does and how big the temp ZIP is meanwhile."""

    def __init__(self, directorio: Path, *, fallo_subida: Exception | None = None):
        self.objetos: dict[str, bytes] = {}
        self.directorio = directorio
        self.fallo_subida = fallo_subida
        self.tam_al_leer: list[int] = []
        self.subidas_en_memoria: list[str] = []
        self.subidas_archivo: list[str] = []

    def _tam_tmp(self) -> int:
        return sum(p.stat().st_size for p in self.directorio.rglob("*.zip"))

    def retrieve(self, key: str) -> bytes:
        self.tam_al_leer.append(self._tam_tmp())
        return self.objetos[key]

    def upload(self, data: bytes, key: str, content_type: str = "application/pdf") -> str:
        self.subidas_en_memoria.append(key)
        self.objetos[key] = data
        return key

    def upload_file(self, path, key: str, content_type: str = "application/zip") -> str:
        if self.fallo_subida is not None:
            raise self.fallo_subida
        self.subidas_archivo.append(key)
        self.objetos[key] = Path(path).read_bytes()
        return key


def _pdf(n: int, tam: int = 64) -> bytes:
    return b"%PDF-1.4 " + bytes([48 + n % 10]) * tam


@pytest.fixture
def tmp(tmp_path):
    d = tmp_path / "zips"
    d.mkdir()
    return d


def _busqueda(db, **kw):
    b = BusquedaPublica(desde=date(2026, 11, 1), hasta=date(2026, 11, 30), tribunales=["259"], estado="lista",
                        creada_at=AHORA - timedelta(days=1), **kw)
    db.add(b)
    db.commit()
    return b


def _dem(db, b, rol, tribunal, *, estado=CONFIRMADA, fecha=date(2026, 11, 5), pdf=None, almacen=None,
         caratulado="BANCO / PEREZ"):
    d = DemandaPublica(rol=rol, tribunal=tribunal, caratulado=caratulado, fecha_ingreso=fecha, litigantes=[],
                       estado_confirmacion=estado)
    db.add(d)
    db.flush()
    if pdf is not None:
        d.pdf_storage_key = f"demandas-publicas/{d.id}.pdf"
        if almacen is not None:
            almacen.objetos[d.pdf_storage_key] = pdf
    db.add(BusquedaPublicaDemanda(busqueda_id=b.id, demanda_id=d.id))
    db.commit()
    return d


def _abrir(almacen, b) -> zipfile.ZipFile:
    return zipfile.ZipFile(io.BytesIO(almacen.objetos[dz.zip_storage_key(b.id)]))


def _construir(db, b, almacen, tmp):
    return dz.construir_zip(db, b.id, backend=almacen, directorio=tmp, ahora=AHORA)


def test_nombre_pdf_is_sanitized():
    assert dz.nombre_pdf("C-1001-2026", "1º Juzgado Civil de Santiago") == "C-1001-2026_1o_Juzgado_Civil_de_Santiago.pdf"
    assert dz.nombre_pdf(" C-5-2026 ", "Juzgado de Letras / Peñaflor (Civil)") == "C-5-2026_Juzgado_de_Letras_Penaflor_Civil.pdf"
    assert dz.nombre_pdf("C-6-2026", "../../etc") == "C-6-2026_etc.pdf"


def test_the_zip_holds_every_stored_pdf_of_the_c_causas_with_unique_names(db, tmp):
    almacen = Almacen(tmp)
    b = _busqueda(db)
    otra = _busqueda(db)
    _dem(db, b, "C-1-2026", "1º Juzgado Civil", pdf=_pdf(1), almacen=almacen)
    _dem(db, b, "C-1-2026", "1o Juzgado Civil", pdf=_pdf(2), almacen=almacen)  # same sanitized name
    _dem(db, b, "C-3-2026", "2º Juzgado Civil", estado=CON_ABOGADO, pdf=_pdf(3), almacen=almacen)
    _dem(db, b, "E-4-2026", "2º Juzgado Civil", pdf=_pdf(4), almacen=almacen)  # not a C causa
    _dem(db, b, "C-5-2026", "2º Juzgado Civil", estado=POR_CONFIRMAR)  # no PDF stored
    _dem(db, otra, "C-6-2026", "2º Juzgado Civil", pdf=_pdf(6), almacen=almacen)  # another search
    r = _construir(db, b, almacen, tmp)
    with _abrir(almacen, b) as zf:
        nombres = zf.namelist()
        assert sorted(nombres) == sorted([
            "C-1-2026_1o_Juzgado_Civil.pdf", "C-1-2026_1o_Juzgado_Civil_2.pdf",
            "C-3-2026_2o_Juzgado_Civil.pdf", "listado.xlsx",
        ])
        contenidos = {zf.read(n) for n in nombres if n.endswith(".pdf")}
    assert contenidos == {_pdf(1), _pdf(2), _pdf(3)}
    assert r == {"pdfs": 3, "faltantes": 0}


def test_the_listado_has_the_four_text_columns_for_every_c_causa(db, tmp):
    almacen = Almacen(tmp)
    b = _busqueda(db)
    _dem(db, b, "C-2-2026", "1º Juzgado Civil", fecha=date(2026, 11, 3), pdf=_pdf(2), almacen=almacen)
    _dem(db, b, "C-9-2026", "2º Juzgado Civil", fecha=date(2026, 11, 7), estado=POR_CONFIRMAR,
         caratulado="COOP / ROJAS")
    _dem(db, b, "V-1-2026", "2º Juzgado Civil")
    _construir(db, b, almacen, tmp)
    with _abrir(almacen, b) as zf:
        wb = load_workbook(io.BytesIO(zf.read("listado.xlsx")))
    assert wb.sheetnames == ["Listado"]
    ws = wb["Listado"]
    filas = [[c.value for c in row] for row in ws.iter_rows()]
    assert filas == [
        ["ROL", "FECHA", "CARATULADO", "TRIBUNAL"],
        ["C-9-2026", "07/11/2026", "COOP / ROJAS", "2º Juzgado Civil"],
        ["C-2-2026", "03/11/2026", "BANCO / PEREZ", "1º Juzgado Civil"],
    ]
    assert all(isinstance(v, str) for fila in filas for v in fila)


def test_the_zip_is_streamed_to_a_temp_file_and_uploaded_from_it(db, tmp):
    almacen = Almacen(tmp)
    b = _busqueda(db)
    for i in range(3):
        _dem(db, b, f"C-{i}-2026", "1º Juzgado Civil", pdf=_pdf(i, GRANDE), almacen=almacen)
    _construir(db, b, almacen, tmp)
    # Before each read, every PDF read earlier is already on disk: never all of them in memory.
    tam = almacen.tam_al_leer
    assert len(tam) == 3
    assert all(tam[i] >= tam[i - 1] + GRANDE for i in range(1, 3))
    assert almacen.subidas_archivo == [dz.zip_storage_key(b.id)]
    assert almacen.subidas_en_memoria == []  # the whole ZIP never goes through memory
    assert list(tmp.iterdir()) == []  # the temp file is removed


def test_the_search_reports_the_ready_state(db, tmp):
    almacen = Almacen(tmp)
    b = _busqueda(db)
    _dem(db, b, "C-1-2026", "1º Juzgado Civil", pdf=_pdf(1), almacen=almacen)
    assert dz.reservar_zip(db, b.id, ahora=AHORA) is True
    db.expire_all()
    assert db.get(BusquedaPublica, b.id).zip_estado == dz.ZIP_PREPARANDO
    assert dz.reservar_zip(db, b.id, ahora=AHORA) is False  # one build at a time
    _construir(db, b, almacen, tmp)
    db.expire_all()
    b = db.get(BusquedaPublica, b.id)
    clave = dz.zip_storage_key(b.id)
    assert clave == f"demandas-publicas/zips/{b.id}.zip"
    assert (b.zip_estado, b.zip_pdfs, b.zip_storage_key, b.zip_generado_at) == (dz.ZIP_LISTA, 1, clave, AHORA)
    assert b.zip_bytes == len(almacen.objetos[clave])
    assert dz.reservar_zip(db, b.id, ahora=AHORA) is True  # a ready ZIP can be built again (replaced)


def test_a_stale_build_can_be_requested_again(db):
    b = _busqueda(db, zip_estado=dz.ZIP_PREPARANDO, zip_generado_at=AHORA - dz.ZIP_PREPARANDO_MAX - timedelta(minutes=1))
    assert dz.reservar_zip(db, b.id, ahora=AHORA) is True


def test_a_pdf_missing_from_storage_is_skipped(db, tmp):
    almacen = Almacen(tmp)
    b = _busqueda(db)
    _dem(db, b, "C-1-2026", "1º Juzgado Civil", pdf=_pdf(1), almacen=almacen)
    _dem(db, b, "C-2-2026", "1º Juzgado Civil", pdf=_pdf(2))  # key stored, object gone (90-day rule)
    r = _construir(db, b, almacen, tmp)
    with _abrir(almacen, b) as zf:
        assert sorted(zf.namelist()) == ["C-1-2026_1o_Juzgado_Civil.pdf", "listado.xlsx"]
    assert r == {"pdfs": 1, "faltantes": 1}
    db.expire_all()
    b = db.get(BusquedaPublica, b.id)
    assert (b.zip_estado, b.zip_pdfs) == (dz.ZIP_LISTA, 1)


def test_a_failed_build_sets_the_error_state_and_cleans_up(db, tmp):
    almacen = Almacen(tmp, fallo_subida=RuntimeError("bucket down"))
    b = _busqueda(db)
    _dem(db, b, "C-1-2026", "1º Juzgado Civil", pdf=_pdf(1), almacen=almacen)
    dz.reservar_zip(db, b.id, ahora=AHORA)
    _construir(db, b, almacen, tmp)
    db.expire_all()
    b = db.get(BusquedaPublica, b.id)
    assert b.zip_estado == dz.ZIP_ERROR
    assert b.zip_storage_key is None
    assert list(tmp.iterdir()) == []
    assert dz.reservar_zip(db, b.id, ahora=AHORA) is True  # it can be requested again


def test_an_empty_search_gives_a_zip_with_only_the_listado(db, tmp):
    almacen = Almacen(tmp)
    b = _busqueda(db)
    r = _construir(db, b, almacen, tmp)
    with _abrir(almacen, b) as zf:
        assert zf.namelist() == ["listado.xlsx"]
    assert r == {"pdfs": 0, "faltantes": 0}
