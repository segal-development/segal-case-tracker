# New PJUD movements to Sysgal (feed for the Sysgal MCP)

When CASE detects a new PJUD movement, Sysgal pulls it every 10 min from `GET /api/sysgal/v1/movimientos` and stores it in a new "Movimientos PJUD" section that its MCP reads. Phase 1 sends the extracted text; an AI summary comes later.

## Specs
- S1 — Each feed item adds `sysgal_causa_id`: Sysgal's `causa.id`, equal to our `sysgal_causas.sysgal_id` linked to the case. Use null when the case is not linked.
- S2 — Each item adds `texto`: the text extracted from the movement's stored document(s) (`Document.texto`), truncated to 20,000 characters with the mark "…[truncado]". It is null when there is no document, the document is not downloaded yet, or the text is empty (scanned PDF).
- S3 — When a movement's text becomes available after the movement was first served, the item reappears in the feed. The resumable cursor covers that update, for example through an `actualizado_at` that moves when the text arrives. Sysgal updates its row idempotently by the movement `id`, which stays stable and unique.
- S4 — Pages hold up to 200 items. Existing fields, the existing cursor semantics for clients that do not send the new parameter, and auth (`X-API-Key`) stay as they are.
- S5 — Only movements from the activation onward matter for Sysgal (Sysgal sets its first cursor to the activation time). No history backfill now.
- S6 — The API doc for ITDS is updated with the new fields and the cursor rule for text updates.

## Tasks
- [ ] T1 — S1–S4, S6: feed fields `sysgal_causa_id`, `texto`, text-update reappearance in the cursor, page size, doc, tests.

## Log
- L1 (16/12, Marcelo): "si CASE cuando obtiene que se ha movido una causa , es decir sabe que hay un movimiento nuevo, enviar ese movimiento a Sysgal para que este lo guarde como tramite interno.. esto es para que el MCP de Sysgal pueda leer la transcripcion o resumen que debe enviar tambien CASE sobre el movimiento nuevo"
- L2 (16/12, Sysgal session via intercom): the MCP only reads Sysgal's DB, so the data must be stored in Sysgal. They agree on pull: a cron every 10 min with a stored `desde` cursor and X-API-Key, idempotent by our movement `id`. They propose a new table `causa_movimiento_pjud` instead of `tramite_causa`, because trámites count in lawyer metrics. Text is capped at 20,000 chars with "…[truncado]", and `texto: null` is allowed. They need the item to reappear when its text arrives later. Only new movements; identifier `sysgal_causa_id` = Sysgal `causa.id`; pages up to 200; no rate limit.
- L3 (16/12, Marcelo): chose the "Movimientos PJUD" section (not trámite interno), text now with the AI summary later, and only new movements from activation.
