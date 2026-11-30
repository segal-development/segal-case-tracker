"""Backfill the structured fields of ``pjud_demandas_publicas`` from the stored text.

No PJUD call. Fills ``materia``, ``documento_codigo``, ``procedimiento`` (only when the
text has a "Procedimiento:" line), ``petitorio``, and cleans the PJUD notice from
``texto_demanda``. Existing values are never overwritten.

Usage:
    poetry run python scripts/backfill_demandas_estructura.py --dry-run
    poetry run python scripts/backfill_demandas_estructura.py --apply
"""
from __future__ import annotations

import argparse
import os
import sys

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.models.demanda_publica import DemandaPublica
from app.services import demanda_estructura as de

BATCH = 200


def _changes(d: DemandaPublica) -> dict:
    texto = d.texto_demanda
    out: dict = {}
    if not texto:
        return out
    if not d.materia and (v := de.extraer_materia(texto)):
        out["materia"] = v
    if not d.documento_codigo and (v := de.extraer_documento_codigo(texto)):
        out["documento_codigo"] = v
    if not d.procedimiento and (v := de.extraer_procedimiento(texto)):
        out["procedimiento"] = v
    if not d.petitorio and (v := de.separar_petitorio(texto)):
        out["petitorio"] = v
    limpio = de.limpiar_texto(texto)
    if limpio != texto:
        out["texto"] = limpio
    return out


def run(session, *, apply: bool) -> dict:
    counts = {"scanned": 0, "changed": 0, "materia": 0, "documento_codigo": 0, "procedimiento": 0, "petitorio": 0, "texto": 0}
    last_id = 0
    while True:
        rows = (
            session.query(DemandaPublica)
            .filter(DemandaPublica.id > last_id)
            .order_by(DemandaPublica.id)
            .limit(BATCH)
            .all()
        )
        if not rows:
            break
        for d in rows:
            counts["scanned"] += 1
            ch = _changes(d)
            if not ch:
                continue
            counts["changed"] += 1
            for k in ch:
                counts[k] += 1
            if apply:
                for k, v in ch.items():
                    setattr(d, "texto_demanda" if k == "texto" else k, v)
        last_id = rows[-1].id
        if apply:
            session.commit()
        else:
            session.expire_all()
    return counts


def _open_session():
    db_url = getattr(settings, "DATABASE_URL", None) or os.environ.get("DATABASE_URL")
    if not db_url:
        raise SystemExit("ERROR: DATABASE_URL not set")
    return sessionmaker(bind=create_engine(db_url))()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Backfill structured demand fields from stored text")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="Print counts, write nothing")
    mode.add_argument("--apply", action="store_true", help="Write the changes")
    args = parser.parse_args(argv)
    session = _open_session()
    counts = run(session, apply=args.apply)
    print(f"[backfill] {'apply' if args.apply else 'dry-run'}")
    for k, v in counts.items():
        print(f"{k}: {v}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
