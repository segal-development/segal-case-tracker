"""Reopen public searches that ended without reviewing every tribunal (S21, searches #2-#4).

For each id: the tribunals whose every day of the range has a ``pjud_tribunal_dia_revisado``
row count as reviewed; every other tribunal is treated as failed (when unsure, pending). The
search goes back to ``pendiente`` with ``tribunales_revisados`` = reviewed count and the failed
tribunals recorded with 0 attempts, so the station resumes only those. No PJUD call.

Usage:
    poetry run python scripts/reabrir_busquedas_fallidas.py --ids 2,3,4 --dry-run
    poetry run python scripts/reabrir_busquedas_fallidas.py --ids 2,3,4 --apply
"""
from __future__ import annotations

import argparse
import os
import sys

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.config import settings
from app.models.busqueda_publica import ESTADOS_ACTIVOS, BusquedaPublica
from app.models.revision_publica import TribunalDiaRevisado
from app.services.pjud_busqueda_fecha import _dias, _tribunales_de


def plan(db: Session, b: BusquedaPublica) -> dict:
    tribunales = _tribunales_de(db, b)
    dias = set(_dias(b.desde, b.hasta))
    revisados_por: dict[str, set] = {}
    for v, f in db.query(TribunalDiaRevisado.tribunal_value, TribunalDiaRevisado.fecha).filter(
        TribunalDiaRevisado.tribunal_value.in_(tribunales or [""])
    ):
        revisados_por.setdefault(v, set()).add(f)
    ok = [t for t in tribunales if dias <= revisados_por.get(t, set())]
    fallidos = [t for t in tribunales if t not in ok]
    return {"id": b.id, "estado": b.estado, "total": len(tribunales), "ok": ok, "fallidos": fallidos}


def run(db: Session, ids: list[int], *, apply: bool) -> list[dict]:
    out = []
    for bid in ids:
        b = db.get(BusquedaPublica, bid)
        if b is None:
            out.append({"id": bid, "accion": "no existe"})
            continue
        p = plan(db, b)
        if b.estado in ESTADOS_ACTIVOS:
            p["accion"] = "omitida: ya está activa"
        elif not p["fallidos"]:
            p["accion"] = "omitida: todos los tribunales ya revisados"
        else:
            p["accion"] = "reabrir"
            if apply:
                b.estado = "pendiente"
                b.tribunales_total = p["total"]
                b.tribunales_revisados = len(p["ok"])
                b.tribunales_fallidos_detalle = {v: {"intentos": 0, "ultimo_error": None} for v in p["fallidos"]}
                b.tribunales_fallidos = len(p["fallidos"])
                b.ultimo_error = None
                b.pausa_hasta = None
                b.terminada_at = None
        out.append(p)
    if apply:
        db.commit()
    return out


def _open_session():
    db_url = getattr(settings, "DATABASE_URL", None) or os.environ.get("DATABASE_URL")
    if not db_url:
        raise SystemExit("ERROR: DATABASE_URL not set")
    return sessionmaker(bind=create_engine(db_url))()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Reopen public searches with unreviewed tribunals")
    parser.add_argument("--ids", required=True, help="Comma-separated search ids, e.g. 2,3,4")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="Print what would change, write nothing")
    mode.add_argument("--apply", action="store_true", help="Write the changes")
    args = parser.parse_args(argv)
    try:
        ids = [int(x) for x in args.ids.split(",") if x.strip()]
    except ValueError:
        raise SystemExit("ERROR: --ids must be integers separated by commas") from None
    session = _open_session()
    print(f"[reabrir] {'apply' if args.apply else 'dry-run'}")
    for p in run(session, ids, apply=args.apply):
        if "total" not in p:
            print(f"#{p['id']}: {p['accion']}")
            continue
        print(
            f"#{p['id']} ({p['estado']}): {len(p['ok'])} revisados, {len(p['fallidos'])} pendientes "
            f"de {p['total']} -> {p['accion']}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
