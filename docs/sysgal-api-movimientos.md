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
  movement's derived content changes. When its document text arrives (downloaded, with text),
  its `resumen` is recomputed. With the activation setting on (see `resumen`), the movement
  **appears once more only when its `resumen` changed**, for example from `null` to the
  extracted content. A text that leaves the `resumen` as it was, still `null` or the same
  content, does not bring it back. A movement whose `resumen` was already there when first
  read appears only once. A one-off recomputation of `resumen` (see below) also brings back,
  once, only the movements whose `resumen` changed. A movement also appears once more when its
  case **gains or loses its Sysgal causa link** (see `motivo_reemision`).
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
   "resumen": "A lo principal, téngase por opuestas las excepciones; traslado al ejecutante para que las conteste dentro de quinto día.\nPlazo: dentro de quinto día",
   "es_historial": false, "motivo_reemision": null}]}
```

New fields (present in every mode):

- `sysgal_causa_id`: Sysgal `causa.id` linked to the case (`sysgal_causas.sysgal_id`). `null` when
  the case is not linked to a Sysgal causa (causas deleted in Sysgal do not count).
- `texto`: the text extracted from the movement's stored document(s), joined by a blank line when
  there are several. Capped at 20,000 characters **including** the mark: a longer text is cut and
  ends with `…[truncado]`. `null` when there is no document, it is not downloaded yet, or its text
  is empty (scanned PDF).
- `resumen`: a short Spanish summary of **what the document says**, built by rules without AI:
  it only quotes or condenses the document text. It never repeats `tramite`, `descripcion`,
  `folio` or `etapa` (those are separate fields). Same input, same output. At most 1,500
  characters (a cut summary ends with `…`, before the plazo line). Lines separated by `\n`:
  - Escritos: the sumilla, one line per part, e.g.
    `En lo principal: Opone excepciones;` / `Primer otrosí: Acompaña documentos`.
  - Resoluciones: the operative part, from the first sentence opening with a resolution formula
    (`Téngase`, `A lo principal`, `Se cita`, `No ha lugar`, `Traslado`, ...), about 600 characters.
  - Plazo (optional last line): when the text states an explicit deadline, the line
    `Plazo: <phrase as written>` follows, e.g. `Plazo: dentro de quinto día`,
    `Plazo: dentro del plazo de diez (10) días hábiles`, `Plazo: plazo de 5 días`. The phrase
    is quoted from the document; CASE never computes a date from it. Recognized forms:
    `plazo de N días`, `dentro de N días (hábiles)`, `dentro de(l) tercero / quinto / décimo …
    día`, with N in digits or words, with or without accents.

  `null` when there is nothing to summarize: no document, not downloaded yet, a scanned PDF
  (no text), or a text with neither a sumilla nor a resolution formula. Show it as "resumen
  pendiente". When the text arrives and yields a summary, the item reappears with it
  (`cursor=actualizado`, same `movimiento_id`).

  Also `null` when not computed: summaries exist only for movements detected from the activation
  setting `sysgal_feed_desde` (CASE `app_text_settings`, ISO date in Chile time) onward; with it
  unset nothing is computed. CASE can recompute a date range with
  `scripts/recalcular_resumenes.py --desde AAAA-MM-DD --hasta AAAA-MM-DD [--aplicar]`. The dry
  run (default) reports how many would change, become `null` or gain a plazo line, and writes
  nothing. `--aplicar` writes and re-emits only the changed ones.
- `es_historial`: `true` when CASE stored the movement while loading the case's **history**, not
  because it detected it as new. That happens on the case's first load in CASE (it had no
  movements yet, e.g. a causa newly incorporated from Sysgal) and on the silent initial load. Set
  once, when the movement is stored. `cursor=actualizado` never serves these rows, so there it is
  always `false`. The other modes still list them, with `es_historial: true`. Movements stored
  before this field existed are `false`, except those created from the `sysgal_feed_desde`
  activation onward in a case whose first movement is also from then on (marked `true`).
- `motivo_reemision`: why the item is served again. `null` on its first emission and when it
  reappears for any other reason (its text arrived, its `resumen` changed). Otherwise:
  - `"gana_causa"`: the movement's case (or a cuaderno of the same ROL and court) just gained its
    Sysgal causa link; `sysgal_causa_id` now carries it.
  - `"pierde_causa"`: the movement's case (or a cuaderno of the same ROL and court) just lost the
    Sysgal causa it was linked to (the causa now points at no case, or at another case).

  Only movements already in this feed are re-emitted (not `es_historial`, detected from the
  `sysgal_feed_desde` activation onward). If one CASE sync moves a movement both ways, CASE applies
  the losses first and the gains last, so it arrives as `"gana_causa"` with its new
  `sysgal_causa_id`. The value is stored and served as is, in every mode.

### How Sysgal applies a reappearing `movimiento_id`

For a `movimiento_id` it already created, Sysgal compares the item's `sysgal_causa_id` with the
one it stored:

1. Same `sysgal_causa_id` -> update the trámite.
2. Different, non-null `sysgal_causa_id` -> move the trámite to that causa.
3. `sysgal_causa_id` null -> delete the trámite **only** when `motivo_reemision` is
   `"pierde_causa"`. A null with any other `motivo_reemision` never deletes.

`movimiento_id` is stable and unique: it is the idempotency key. Times are naive UTC (as before).
`documento_ruta` can be turned into a temporary URL with `GET /api/sysgal/v1/documentos/url?ruta=`.
