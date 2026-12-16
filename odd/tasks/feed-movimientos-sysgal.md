# New PJUD movements to Sysgal (feed for the Sysgal MCP)

When CASE detects a new PJUD movement, Sysgal pulls it every 10 min from `GET /api/sysgal/v1/movimientos` and stores it in a new "Movimientos PJUD" section that its MCP reads. Phase 1 sends the extracted text; an AI summary comes later.

## Specs
- S1 — Each feed item adds `sysgal_causa_id`: Sysgal's `causa.id`, equal to our `sysgal_causas.sysgal_id` linked to the case. Use null when the case is not linked.
- S2 — Each item adds `texto`: the text extracted from the movement's stored document(s) (`Document.texto`), truncated to 20,000 characters with the mark "…[truncado]". It is null when there is no document, the document is not downloaded yet, or the text is empty (scanned PDF).
- S3 — When a movement's text becomes available after the movement was first served, the item reappears in the feed. The resumable cursor covers that update, for example through an `actualizado_at` that moves when the text arrives. Sysgal updates its row idempotently by the movement `id`, which stays stable and unique.
- S4 — Pages hold up to 200 items. Existing fields, the existing cursor semantics for clients that do not send the new parameter, and auth (`X-API-Key`) stay as they are.
- S5 — Only movements from the activation onward matter for Sysgal (Sysgal sets its first cursor to the activation time). No history backfill now.
- S6 — The API doc for ITDS is updated with the new fields and the cursor rule for text updates.

- S7 — AI summary (Marcelo via Sysgal, 16/12). Each item carries `resumen`: a short Spanish summary of the movement, made by Claude Haiku (Anthropic API) from the movement fields plus `Document.texto`. It is null until ready. When it becomes ready, the item reappears in the opt-in cursor (same mechanism as S3).
  - S7.1 The summary job runs on the API side as a background/scheduled job, never on the station. It only handles movements created after the activation date setting (`sysgal_feed_desde`).
  - S7.2 Config: `ANTHROPIC_API_KEY` (secret, Secret Manager/.env, never logged); model `claude-haiku-5-5`; feature switch `SYSGAL_RESUMEN_ENABLED`, default off; max input chars; a per-day cap.
  - S7.3 Failures back off and retry. The cost per summary is logged/counted so a monthly cost can be estimated.
  - S7.4 A movement with no text (no document, or a scanned PDF) is summarized from its tramite/descripcion alone, marked as such.

## Tasks
- [ ] T2 — S7: AI summary job (Claude Haiku), `resumen` field, reappearance, switch, caps, tests (no real API calls in tests).
- [x] T1 — S1–S4, S6: feed fields `sysgal_causa_id`, `texto`, text-update reappearance in the cursor, page size, doc, tests.

## Log
- L1 (16/12, Marcelo): "si CASE cuando obtiene que se ha movido una causa , es decir sabe que hay un movimiento nuevo, enviar ese movimiento a Sysgal para que este lo guarde como tramite interno.. esto es para que el MCP de Sysgal pueda leer la transcripcion o resumen que debe enviar tambien CASE sobre el movimiento nuevo"
- L2 (16/12, Sysgal session via intercom): the MCP only reads Sysgal's DB, so the data must be stored in Sysgal. They agree on pull: a cron every 10 min with a stored `desde` cursor and X-API-Key, idempotent by our movement `id`. They propose a new table `causa_movimiento_pjud` instead of `tramite_causa`, because trámites count in lawyer metrics. Text is capped at 20,000 chars with "…[truncado]", and `texto: null` is allowed. They need the item to reappear when its text arrives later. Only new movements; identifier `sysgal_causa_id` = Sysgal `causa.id`; pages up to 200; no rate limit.
- L3 (16/12, Marcelo): chose the "Movimientos PJUD" section (not trámite interno), text now with the AI summary later, and only new movements from activation.
- L4 (16/12, Sysgal via intercom, relaying Marcelo's decisions): AI summary, not full text. Only new movements. It must be stored as a TRÁMITE INTERNO in Sysgal, with its own type excluded from metrics; that is Sysgal-side. Per-item fields: id, sysgal_causa_id, fecha, etapa, tramite, descripcion, folio, rol, resumen (null until ready, reappears when ready), url del documento.
- L5 (16/12, Marcelo): AI provider Claude Haiku (Anthropic). Marcelo creates an API key with a monthly spend cap.
- L6 (16/12, T1): opt-in `cursor=actualizado` (requires `desde`) orders by `(coalesce(movements.actualizado_at, created_at), id)`; `actualizado_at` means "the movement's derived content changed" and is set only through `app.models.movement.mark_movement_content_updated` (migration 109); today the document downloader calls it when a movement-linked document stores non-empty text, and T2 calls it when `resumen` is ready. Without `cursor` the feed is unchanged. `per_page` keeps its existing max of 1000 (200 fits). The 20,000-char cap includes the "…[truncado]" mark; several documents are joined by a blank line. Doc: `docs/sysgal-api-movimientos.md`.
