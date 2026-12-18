"""(Re)compute ``movements.resumen`` (S7/S9, rule-based Sysgal summary) for a date range.

One-off command. The range is by detection date (``created_at``), in Chilean calendar
days, both ends inclusive. By default it is a DRY RUN: it reports how many summaries
would change, how many become null (no document content, S9.3) and how many gain a
"Plazo: ..." line (S9.2), and writes NOTHING (it never commits). With ``--aplicar`` it
writes only the changed rows and marks each one updated (``mark_movement_content_updated``)
so the Sysgal feed (``cursor=actualizado``) serves it once more (S9.4). Idempotent.

It does not look at ``sysgal_feed_desde``: the explicit range is the operator's choice.

Run:
    PYTHONPATH=$(pwd) poetry run python scripts/recalcular_resumenes.py --desde 2026-12-17 --hasta 2026-12-20
    PYTHONPATH=$(pwd) poetry run python scripts/recalcular_resumenes.py --desde 2026-12-17 --hasta 2026-12-20 --aplicar

``compute`` is the testable core (injected session); ``main`` owns the real ``SessionLocal``.
"""
import argparse
import os
from datetime import date, timedelta

os.environ.setdefault("ENVIRONMENT", "production")

MUESTRAS = 3


def compute(db, desde: date, hasta: date, *, aplicar: bool = False) -> dict:
    """Recompute every summary in the range; persist the changed ones only when *aplicar*."""
    from app.models.document import Document
    from app.models.movement import Movement, mark_movement_content_updated
    from app.services.app_settings import parse_feed_desde
    from app.services.resumen_movimiento import resumir, tiene_plazo

    inicio = parse_feed_desde(desde.isoformat())
    fin = parse_feed_desde((hasta + timedelta(days=1)).isoformat())
    movements = (
        db.query(Movement)
        .filter(Movement.created_at >= inicio, Movement.created_at < fin)
        .order_by(Movement.created_at, Movement.id)
        .all()
    )
    texts: dict[int, list[str]] = {}
    if movements:
        for movement_id, texto in (
            db.query(Document.movement_id, Document.texto)
            .filter(
                Document.movement_id.in_([m.id for m in movements]),
                Document.status == "stored",
                Document.texto.isnot(None),
            )
            .order_by(Document.movement_id, Document.id)
            .all()
        ):
            if texto and texto.strip():
                texts.setdefault(movement_id, []).append(texto)

    cambiados: list[tuple[int, str | None]] = []
    a_null = con_plazo = 0
    for movement in movements:
        nuevo = resumir(
            movement.procedure, movement.description, movement.folio, movement.stage,
            "\n\n".join(texts.get(movement.id, [])) or None,
        )
        if nuevo != movement.resumen:
            cambiados.append((movement.id, nuevo))
            a_null += nuevo is None
            con_plazo += tiene_plazo(nuevo) and not tiene_plazo(movement.resumen)

    if aplicar:
        por_id = {m.id: m for m in movements}
        for movement_id, nuevo in cambiados:
            por_id[movement_id].resumen = nuevo
            mark_movement_content_updated(db, movement_id)
        db.commit()
    else:
        db.rollback()

    return {
        "total": len(movements),
        "cambiados": len(cambiados),
        "a_null": a_null,
        "con_plazo": con_plazo,
        "aplicado": aplicar,
        "muestras": [nuevo for _id, nuevo in cambiados[:MUESTRAS]],
    }


def reporte(result: dict) -> str:
    """One-line summary of a ``compute`` result."""
    estado = "listo" if result["aplicado"] else "simulado"
    return (
        f"{estado}: {result['total']} movimientos, {result['cambiados']} con cambios "
        f"({result['a_null']} quedan en null, {result['con_plazo']} ganan línea de plazo)."
    )


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Recalcula movements.resumen para un rango de fechas de detección (Chile)."
    )
    parser.add_argument("--desde", type=date.fromisoformat, required=True, help="AAAA-MM-DD, inclusive")
    parser.add_argument("--hasta", type=date.fromisoformat, required=True, help="AAAA-MM-DD, inclusive")
    parser.add_argument(
        "--aplicar",
        action="store_true",
        help="Escribe los cambios. Sin esta opción solo reporta (no escribe NADA).",
    )
    return parser.parse_args(argv)


def main(argv=None) -> None:
    args = parse_args(argv)
    from app.core.database import SessionLocal

    db = SessionLocal()
    try:
        print("recalculando..." if args.aplicar else "DRY-RUN (no se escribe nada)...")
        result = compute(db, args.desde, args.hasta, aplicar=args.aplicar)
        print(reporte(result))
        for muestra in result["muestras"]:
            print("---\n" + (muestra if muestra is not None else "(null)"))
    finally:
        db.close()


if __name__ == "__main__":
    main()
