# PJUD consulta must fetch the case of the right tribunal

On 14/12/2026 case C-10221-2026 of the 15º Juzgado Civil de Santiago (CAR S.A. / LARA, case 26856) showed the parties of C-10221-2026 of the 17º Juzgado Civil (PROMOTORA CMR FALABELLA / BALLADARES). The ROL repeats across 10 Santiago courts.

## Specs
- S1 — `CivilScraper.consulta_by_rol` fetches the case of the expected tribunal. It passes the court's `pjud_tribunal` when it is known. Otherwise it reads every result row, matches the row's tribunal column against the case's court name (normalized), and opens only that row. With no match, or with an ambiguous match, it returns "not found" (it never guesses).
- S2 — After parsing, the detail's tribunal must match the expected court; a mismatch is a dedicated error, handled as "not found" by every caller (sync_via_consulta, Sysgal incorporation). Nothing is persisted on a mismatch.
- S3 — `ingest_service` lookups by ROL (lines ~524, ~643, ~739) never pick an arbitrary case. They use the court when the payload carries it. When several cases share the ROL and the court cannot decide, they refuse and log instead of writing.
- S4 — `_pick_db_case_for_api_case` never falls back to the lowest id when several cases share the ROL and none matches the tribunal. It skips and logs.
- S5 — Cleanup by self-healing. Since S1/S2, a fetch always comes from the right tribunal. On every such verified fetch (consulta or Mis Causas), reconcile the case's stored litigantes and movements against the fresh detail:
  - S5.1 Litigantes and movements of the case that are absent from the verified detail are removed, but only when the fetch is complete (the detail parsed with its litigantes and movements tables). The removed rows are first copied to a backup table, with the case id, the reason, a timestamp and the full row as JSON, so they can be restored.
  - S5.2 A setting switch, `reconciliar_por_tribunal`, defaults to dry run. In dry run nothing is deleted; it only logs and counts (per case and in total) what would be removed. Real removal needs the switch set to "on" after Marcelo reviews the dry-run numbers.
  - S5.3 Cases incorporated from Sysgal (`sysgal_incorporaciones.case_id`, 3,648 cases, case 26856 among them) are put first in the detail rotation (`last_detail_checked_at` set to NULL) by a one-shot, idempotent admin action or script.
  - S5.4 Safety brake: if a single fetch would remove more than half of a case's movements, or all of its litigantes, nothing is removed. The case is logged and counted for manual review.
  - S5.5 Movements or alerts that drive deadlines (plazos) must be handled consistently: removing a movement must not leave orphan alerts or plazos pointing at it. Recompute what the normal sync recomputes.
## Tasks
- [x] T1 — S1–S4: code fix with tests (a fake search HTML with 3 tribunals for one ROL, the target being the 2nd; the ingest path with two same-ROL cases; mismatch guard).
- [ ] T2 — S5.1–S5.5: reconcile on verified fetch (backup table, dry-run switch, brake, dependent rows), re-prioritize incorporated cases, tests.

## Log
- L1 (14/12, Marcelo): forwarded the diagnosis of C-10221-2026 with screenshots (PJUD shows the ROL in 10 courts). He approved the fix and the cleanup: "SI dale con todo hermano".
- L2 (14/12): explorer root cause — civil.py:1207 tribunal="0" and civil.py:1300 take the first `detalleCausaCivil`. Callers: sync_service.py:4032/4045/4114 and sysgal_incorporacion_pjud.py:152-214 via sync_scheduler.py:419/479. `_sync_entities` never deletes, so wrong rows stick. Prod: case 26856's litigantes were created 5 s after the case (incorporation, 27/11). Heuristics: 287 cases whose DDO name does not match `Case.defendant`; 1,231 cases sharing litigante keys with a same-ROL case in another court (noisy).
- L3 (14/12): PR #518 merged and deployed (99e1ab3); station restart requested. Prod: no case has a NULL court; all 192 court names match the PJUD catalogue; 17,809/18,055 have pjud_tribunal. Name-based detectors are unreliable: case 26856 holds both the CAR/LARA and the CMR/BALLADARES rows, and "CAR S.A." has no token of 4+ characters. Heuristics flag 206–298 cases. 3,648 cases came through Sysgal incorporation, 735 of them with a ROL repeated in our DB. Decision: self-healing reconciliation on each verified fetch (no extra PJUD load), with a backup table, a dry run first and a brake.
