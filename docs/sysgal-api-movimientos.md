# Sysgal API — `GET /api/sysgal/v1/movimientos`

PJUD movements detected by CASE, for the "Movimientos PJUD" section that the Sysgal MCP reads.
Read-only, pull (Sysgal's cron, every 10 min). Auth: `X-API-Key` (same key as the other
`/api/sysgal/v1` endpoints; missing or wrong key -> 401). No rate limit.

## Query

| Param | Notes |
|---|---|
| `cursor` | Optional. Only value: `actualizado` (anything else -> 422). Selects the text-update cursor below and **requires** `desde` (else 422 `cursor=actualizado requiere 'desde'`). Without it the endpoint behaves exactly as before. |
| `desde` | Opaque cursor: an exclusive position `(timestamp, id)`. Use the `next_cursor` of the previous response. Invalid -> 422 `Cursor 'desde' inválido`. |
| `page`, `per_page` | Default 1 / 100, `per_page` 1..1000. Sysgal uses `per_page=200`. |

### Modes

- **No `desde`, no `cursor`** (unchanged): movements detected yesterday (Chilean calendar day),
  newest first. `next_cursor` is only returned on the last page.
- **`desde` without `cursor`** (unchanged): every movement after the `(created_at, id)` position,
  oldest first. A movement is served once, when it is detected; a later text does not bring it back.
- **`cursor=actualizado&desde=...`** (for Sysgal): every movement after the
  `(coalesce(actualizado_at, created_at), id)` position, ascending. `actualizado_at` moves whenever the
  movement's derived content changes: its text becoming available (its document was downloaded
  and had text), which also recomputes its `resumen`. So a movement first served with
  `texto: null` **appears once more** when its text arrives (with the new `texto` and `resumen`).
  A movement whose text was already there when first read appears only once. A one-off
  recomputation of `resumen` (see below) also brings the changed movements back once.
  This mode **excludes a case's history** (`es_historial: true`, below): only movements detected
  as new are served, and `total` and `next_cursor` count only those.

### How Sysgal starts and resumes

1. First call: `desde` = the activation time with id `0`. The cursor is the base64url encoding,
   without `=` padding, of the JSON array `["<UTC ISO time with Z>", 0]`. Example for activation
   at `2026-12-17T12:00:00Z`: JSON `["2026-12-17T12:00:00Z",0]` ->
   `desde=WyIyMDI2LTEyLTE3VDEyOjAwOjAwWiIsMF0`. Only movements from then on are served (no history).
2. Request `GET /api/sysgal/v1/movimientos?cursor=actualizado&desde=<cursor>&per_page=200`.
3. Store each item by `movimiento_id` (upsert: insert, or overwrite the row if it exists). A
   reappearing item carries the same `movimiento_id` with the new `texto` and `resumen`.
4. If `next_cursor` is not null, store it as the new `desde`. If `has_more` is true, repeat step 2
   right away with it. If `next_cursor` is null (no new items), keep the stored `desde`.

Always use `next_cursor`; do not page with `page` in this mode. The `total` is the count of
items after `desde`.

## Response

```json
{"fecha_deteccion": null, "total": 1, "page": 1, "per_page": 200,
 "next_cursor": "WyIyMDI2LTEyLTE3VDEzOjA1OjEwLjEyMzQ1NloiLDQ1Njdd", "has_more": false,
 "items": [{
   "movimiento_id": 4567, "fecha_movimiento": "2026-12-17T00:00:00",
   "encontrado_at": "2026-12-17T13:05:10.123456", "etapa": "Discusión", "tramite": "Resolución",
   "descripcion": "Téngase presente", "folio": "12", "causa_id": 55, "rol": "C-123-2026",
   "caratulado": "BANCO/CLIENTE", "rut_cliente": "18765432-1",
   "documento_url": "https://...", "documento_ruta": "gs://...",
   "sysgal_causa_id": 102, "texto": "PODER JUDICIAL ... ",
   "resumen": "Resolución — Téngase presente (folio 12, etapa Discusión)\nTéngase presente el patrocinio y poder conferido.",
   "es_historial": false}]}
```

New fields (present in every mode):

- `sysgal_causa_id`: Sysgal `causa.id` linked to the case (`sysgal_causas.sysgal_id`). `null` when
  the case is not linked to a Sysgal causa (causas deleted in Sysgal do not count).
- `texto`: the text extracted from the movement's stored document(s), joined by a blank line when
  there are several. Capped at 20,000 characters **including** the mark: a longer text is cut and
  ends with `…[truncado]`. `null` when there is no document, it is not downloaded yet, or its text
  is empty (scanned PDF).
- `resumen`: a short Spanish summary built by rules, without AI: it only quotes or condenses what
  the movement and its document say. Same input, same output. At most 1,500 characters (a cut
  summary ends with `…`). Lines separated by `\n`:
  - First line, always: `<tramite> — <descripcion>`, plus `(folio N, etapa X)` when present.
  - Escritos: the sumilla, one line per part, e.g.
    `En lo principal: Opone excepciones;` / `Primer otrosí: Acompaña documentos`.
  - Resoluciones: the operative part, from the first sentence opening with a resolution formula
    (`Téngase`, `A lo principal`, `Se cita`, `No ha lugar`, `Traslado`, ...), about 600 characters.
  - No text yet (no document, not downloaded, or a scanned PDF): the first line plus
    `(sin texto del documento)`. When the text arrives the summary is recomputed and the item
    reappears (`cursor=actualizado`).
  - Text without a sumilla or a resolution formula: only the first line.

  `null` when not computed: summaries exist only for movements detected from the activation
  setting `sysgal_feed_desde` (CASE `app_text_settings`, ISO date in Chile time) onward; with it
  unset nothing is computed. CASE can recompute a date range with
  `scripts/recalcular_resumenes.py --desde AAAA-MM-DD --hasta AAAA-MM-DD [--aplicar]` (dry run
  by default).
- `es_historial`: `true` when CASE stored the movement while loading the case's **history**, not
  because it detected it as new. That happens on the case's first load in CASE (it had no
  movements yet, e.g. a causa newly incorporated from Sysgal) and on the silent initial load. Set
  once, when the movement is stored. `cursor=actualizado` never serves these rows, so there it is
  always `false`. The other modes still list them, with `es_historial: true`. Movements stored
  before this field existed are `false`, except those created from the `sysgal_feed_desde`
  activation onward in a case whose first movement is also from then on (marked `true`).

`movimiento_id` is stable and unique: it is the idempotency key. Times are naive UTC (as before).
`documento_ruta` can be turned into a temporary URL with `GET /api/sysgal/v1/documentos/url?ruta=`.
