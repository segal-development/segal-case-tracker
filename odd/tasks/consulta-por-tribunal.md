# PJUD consulta must fetch the case of the right tribunal

On 14/12/2026 case C-10221-2026 of the 15º Juzgado Civil de Santiago (CAR S.A. / LARA, case 26856) showed the parties of C-10221-2026 of the 17º Juzgado Civil (PROMOTORA CMR FALABELLA / BALLADARES). The ROL repeats across 10 Santiago courts.

## Specs
- S1 — `CivilScraper.consulta_by_rol` fetches the case of the expected tribunal. It passes the court's `pjud_tribunal` when it is known. Otherwise it reads every result row, matches the row's tribunal column against the case's court name (normalized), and opens only that row. With no match, or with an ambiguous match, it returns "not found" (it never guesses).
- S2 — After parsing, the detail's tribunal must match the expected court; a mismatch is a dedicated error, handled as "not found" by every caller (sync_via_consulta, Sysgal incorporation). Nothing is persisted on a mismatch.
- S3 — `ingest_service` lookups by ROL (lines ~524, ~643, ~739) never pick an arbitrary case. They use the court when the payload carries it. When several cases share the ROL and the court cannot decide, they refuse and log instead of writing.
- S4 — `_pick_db_case_for_api_case` never falls back to the lowest id when several cases share the ROL and none matches the tribunal. It skips and logs.
- S5 — Cleanup (separate task, after S1–S4 are deployed). Produce a dry-run list of affected cases. Then, after a backup, remove the litigantes, movements and documents that came from the wrong tribunal, and re-fetch with the fixed scraper.

## Tasks
- [ ] T1 — S1–S4: code fix with tests (a fake search HTML with 3 tribunals for one ROL, the target being the 2nd; the ingest path with two same-ROL cases; mismatch guard).
- [ ] T2 — S5: affected-case report (dry run), backup, cleanup, refetch.

## Log
- L1 (14/12, Marcelo): forwarded the diagnosis of C-10221-2026 with screenshots (PJUD shows the ROL in 10 courts). He approved the fix and the cleanup: "SI dale con todo hermano".
- L2 (14/12): explorer root cause — civil.py:1207 tribunal="0" and civil.py:1300 take the first `detalleCausaCivil`. Callers: sync_service.py:4032/4045/4114 and sysgal_incorporacion_pjud.py:152-214 via sync_scheduler.py:419/479. `_sync_entities` never deletes, so wrong rows stick. Prod: case 26856's litigantes were created 5 s after the case (incorporation, 27/11). Heuristics: 287 cases whose DDO name does not match `Case.defendant`; 1,231 cases sharing litigante keys with a same-ROL case in another court (noisy).
