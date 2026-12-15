"""S33.4 ZIP per search: every stored demand PDF of its C causas + ``listado.xlsx`` (the S33.2 sheet).

Built on the API side (FastAPI background task), never on the station: it reads only our private
storage, never PJUD. Memory stays bounded: the PDFs are read one at a time and written straight into a
temp ZIP file on disk (``ZIP_STORED``: PDFs are already compressed), and the finished file is uploaded
from disk. The ZIP is stored privately under ``demandas-publicas/zips/<busqueda_id>.zip`` (the bucket's
90-day rule on ``demandas-publicas/`` applies) and is downloaded only through the secret link.

State on the search (``BusquedaPublica.zip_*``): ``reservar_zip`` moves it to ``preparando`` (one build
at a time; a build stuck longer than ``ZIP_PREPARANDO_MAX`` can be asked again), ``construir_zip`` ends
it ``lista`` (size, PDF count, date, key) or ``error``. Building again replaces the old ZIP.
"""

from __future__ import annotations

import io
import logging
import re
import shutil
import tempfile
import unicodedata
import zipfile
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import IO

from openpyxl import Workbook
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.models.busqueda_publica import BusquedaPublica, BusquedaPublicaDemanda
from app.models.demanda_publica import DemandaPublica
from app.services import demanda_estructura as de
from app.services import storage_service
from app.services.pjud_busqueda_fecha import rol_c_sql

logger = logging.getLogger(__name__)

ZIP_PREPARANDO, ZIP_LISTA, ZIP_ERROR = "preparando", "lista", "error"
#: A build still "preparando" after this is taken as abandoned (e.g. the API restarted mid-build).
ZIP_PREPARANDO_MAX = timedelta(hours=2)
LISTADO = "listado.xlsx"
CONTENT_TYPE = "application/zip"

ZIP_EN_PREPARACION = "El ZIP de esta búsqueda se está preparando. Vuelve a intentarlo en unos minutos."
ZIP_NO_PREPARADO = "El ZIP de esta búsqueda no está disponible. Pídelo con «Descargar ZIP»."
ZIP_FALLIDO = "No se pudo preparar el ZIP de esta búsqueda. Vuelve a pedirlo."


def zip_storage_key(busqueda_id: int) -> str:
    return f"demandas-publicas/zips/{int(busqueda_id)}.zip"


def _sanitizar(texto) -> str:
    """ASCII letters, digits, "_" and "-" only (accents folded, "º" → "o"); other runs become one "_"."""
    plano = unicodedata.normalize("NFKD", str(texto or "")).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"_+", "_", re.sub(r"[^A-Za-z0-9_-]+", "_", plano)).strip("_")


def nombre_pdf(rol, tribunal) -> str:
    """``<ROL>_<TRIBUNAL>.pdf``, sanitized to [A-Za-z0-9_-]."""
    partes = [p for p in (_sanitizar(rol), _sanitizar(tribunal)) if p]
    return f"{'_'.join(partes) or 'demanda'}.pdf"


def _unico(nombre: str, usados: set[str]) -> str:
    """The name, or ``<base>_2.pdf``, ``<base>_3.pdf``… when it was already used in this ZIP."""
    base, n, candidato = nombre[: -len(".pdf")], 1, nombre
    while candidato in usados:
        n += 1
        candidato = f"{base}_{n}.pdf"
    usados.add(candidato)
    return candidato


def _filas(db: Session, busqueda_id: int) -> list:
    """Every C causa of the search (S33.1), as light rows (no demand text): S33.2 order."""
    return (
        db.query(
            DemandaPublica.id,
            DemandaPublica.rol,
            DemandaPublica.fecha_ingreso,
            DemandaPublica.caratulado,
            DemandaPublica.tribunal,
            DemandaPublica.pdf_storage_key,
        )
        .join(BusquedaPublicaDemanda, BusquedaPublicaDemanda.demanda_id == DemandaPublica.id)
        .filter(BusquedaPublicaDemanda.busqueda_id == busqueda_id, rol_c_sql())
        .order_by(DemandaPublica.fecha_ingreso.desc(), DemandaPublica.rol)
        .all()
    )


def _escribir_listado(ruta: Path, filas: list) -> None:
    """S33.2 sheet ``Listado``: ROL, FECHA, CARATULADO, TRIBUNAL, every cell text (streamed workbook)."""
    wb = Workbook(write_only=True)
    ws = wb.create_sheet(de.HOJA_LISTADO)
    ws.append(list(de.COLUMNAS_LISTADO))
    for f in filas:
        ws.append(list(de.fila_listado(f.rol, f.fecha_ingreso, f.caratulado, f.tribunal).values()))
    wb.save(ruta)


def _subir_archivo(backend, ruta: Path, clave: str) -> None:
    """Upload a file from disk without reading it whole into memory."""
    if hasattr(backend, "upload_file"):
        backend.upload_file(ruta, clave, CONTENT_TYPE)
    elif isinstance(backend, storage_service.GCSStorageBackend):
        backend._get_bucket().blob(clave).upload_from_filename(str(ruta), content_type=CONTENT_TYPE)
    elif isinstance(backend, storage_service.LocalStorageBackend):
        destino = backend._path(clave)
        destino.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ruta, destino)
    else:  # an unknown backend only offers bytes
        backend.upload(ruta.read_bytes(), clave, CONTENT_TYPE)


def abrir_zip(backend, clave: str) -> IO[bytes]:
    """A readable stream of the stored ZIP (raises when it is not there)."""
    if hasattr(backend, "open_stream"):
        return backend.open_stream(clave)
    if isinstance(backend, storage_service.GCSStorageBackend):
        blob = backend._get_bucket().blob(clave)
        if not blob.exists():
            raise FileNotFoundError(clave)
        return blob.open("rb")
    if isinstance(backend, storage_service.LocalStorageBackend):
        return open(backend._path(clave), "rb")  # noqa: SIM115 — closed by the streaming response
    return io.BytesIO(backend.retrieve(clave))


def reservar_zip(db: Session, busqueda_id: int, *, ahora: datetime | None = None) -> bool:
    """Atomically move the search to ``preparando``. False when a build is already running."""
    ahora = ahora or datetime.utcnow()
    tomadas = (
        db.query(BusquedaPublica)
        .filter(
            BusquedaPublica.id == busqueda_id,
            or_(
                BusquedaPublica.zip_estado.is_(None),
                BusquedaPublica.zip_estado != ZIP_PREPARANDO,
                BusquedaPublica.zip_generado_at.is_(None),
                BusquedaPublica.zip_generado_at < ahora - ZIP_PREPARANDO_MAX,
            ),
        )
        .update(
            {BusquedaPublica.zip_estado: ZIP_PREPARANDO, BusquedaPublica.zip_generado_at: ahora},
            synchronize_session=False,
        )
    )
    db.commit()
    return tomadas == 1


def construir_zip(db: Session, busqueda_id: int, *, backend=None, directorio: Path | str | None = None,
                  ahora: datetime | None = None) -> dict:
    """Build, store and record the ZIP of one search. Never raises: a failure sets ``zip_estado`` "error".

    A PDF whose key is not this causa's own PDF key, or that is missing from storage (deleted by the
    90-day rule), is skipped and counted in ``faltantes``. Returns ``{pdfs, faltantes}``.
    """
    resumen = {"pdfs": 0, "faltantes": 0}
    clave = zip_storage_key(busqueda_id)
    try:
        backend = backend or storage_service.get_storage_backend()
        filas = _filas(db, busqueda_id)
        with tempfile.TemporaryDirectory(dir=directorio) as tmp:
            ruta = Path(tmp) / f"{int(busqueda_id)}.zip"
            usados: set[str] = set()
            with open(ruta, "wb") as fh, zipfile.ZipFile(fh, "w", zipfile.ZIP_STORED, allowZip64=True) as zf:
                for f in filas:
                    if not f.pdf_storage_key:
                        continue
                    if f.pdf_storage_key != storage_service.demanda_publica_pdf_key(f.id):
                        resumen["faltantes"] += 1
                        continue
                    try:
                        data = backend.retrieve(f.pdf_storage_key)
                    except Exception as exc:  # noqa: BLE001 — one missing PDF never fails the ZIP
                        logger.warning("Demandas ZIP: PDF not available (demanda %s, %s)", f.id, type(exc).__name__)
                        resumen["faltantes"] += 1
                        continue
                    zf.writestr(_unico(nombre_pdf(f.rol, f.tribunal), usados), data)
                    del data
                    fh.flush()  # on disk before the next PDF is read
                    resumen["pdfs"] += 1
                listado = Path(tmp) / LISTADO
                _escribir_listado(listado, filas)
                zf.write(listado, LISTADO, compress_type=zipfile.ZIP_DEFLATED)
            tam = ruta.stat().st_size
            _subir_archivo(backend, ruta, clave)
        b = db.get(BusquedaPublica, busqueda_id)
        b.zip_estado, b.zip_generado_at = ZIP_LISTA, ahora or datetime.utcnow()
        b.zip_bytes, b.zip_pdfs, b.zip_storage_key = tam, resumen["pdfs"], clave
        db.commit()
    except Exception:
        logger.exception("Demandas ZIP: build failed (busqueda %s)", busqueda_id)
        db.rollback()
        b = db.get(BusquedaPublica, busqueda_id)
        if b is not None:
            b.zip_estado, b.zip_generado_at = ZIP_ERROR, ahora or datetime.utcnow()
            db.commit()
    return resumen


def construir_zip_en_segundo_plano(fabrica: Callable[[], Session], busqueda_id: int) -> None:
    """Background-task entry point: its own DB session, closed at the end."""
    db = fabrica()
    try:
        construir_zip(db, busqueda_id)
    finally:
        db.close()
