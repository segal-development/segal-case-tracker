# Station resilience after the 04/12 outage

What happened on 04/12/2026: the PJUD started rejecting the 5G connection ("La URL solicitada ha sido rechazada", F5 support page). The station kept retrying, then stopped at its startup check. Tracking (seguimiento) and the public search both fell, and recovery needed hand-typed PowerShell. Search #4 (one day, 230 tribunals) took 3 days.

## Specs

- **S1 — Stop on a PJUD block.** When any PJUD page returns the rejection page ("La URL solicitada ha sido rechazada", with "Su numero de soporte es"), the station stops every PJUD activity (tracking, public search, documents, incorporation) until `pjud_bloqueo_hasta` = now + `PJUD_BLOQUEO_PAUSA_HORAS` (default 6). It sends one Telegram alert per block: "El PJUD rechazó la conexión de la estación (IP <ip>). Pausa hasta las HH:MM." Every job checks the pause before opening a browser. Once the pause ends, activity resumes on its own. If the next attempt is rejected again, the pause starts over.
- **S2 — Tracking comes first.** The public search does not run while tracking is unhealthy, meaning the last 3 sync runs on the station ended `failed`. Each such cycle is logged as a skip, not counted as a failure. It runs again on its own once a sync completes.
- **S3 — A full day in 12–14 hours.** L2: "la idea de hacer el punto 1 es que no demore 3 o 4 dias... a lo mas de 12 a 14 horas".
  - **S3.1 — Pacing:** the default daily cap on public-search reads is removed (`PUBLICO_FECHA_MAX_DETALLES` default 0 = no daily cap). The hourly budget defaults to 90 (`PUBLICO_MAX_ACCIONES_HORA`), and the pauses stay random (S22).
  - **S3.2 — PDF read later:** during a search each causa is opened once (the modal), and the demand PDF is not read. RUT, token and parties come from the modal. The PDF text, its structure and the monto are completed afterwards by the existing backfill (S24.4) inside the same hourly budget, only when no search has work.
  - **S3.3 — One search per date range:** the first attempt uses corte "Todos" with no tribunal. If PJUD refuses that (validation popup or error), the search falls back to the current per-tribunal loop, with no data loss. The progress card keeps working either way: "Revisados X de Y tribunales" counts the tribunals present in the single result as reviewed.
- **S4 — Startup script in the repo.** The station launcher lives in the repo (`scripts/station/run-worker.ps1`) and the scheduled tasks run that copy, so it updates with `git pull` like the rest of the code. Its PJUD startup check is the one that works today: a POST to `sessionN.php` with a 60 s timeout that accepts 200 or 302. If the PJUD rejection page is detected, it waits instead of starting. A Mac-side script (`scripts/station/instalar-desde-mac.sh`) installs it over SSH in one command.
- **S5 — Restore safe pace overrides.** The station env overrides added on 04/12 (`PUBLICO_MAX_ACCIONES_HORA="120"`, `PUBLICO_FECHA_MAX_DETALLES="1000"`) are removed once S3 is deployed, so the defaults apply.
- **S6 — One lawyer can never hang tracking.** Each lawyer's sync (per competencia) has a hard time limit, `SYNC_LAWYER_MAX_MINUTES` (default 180; was 45, see L9). When it runs out, that lawyer's sync is cancelled, the browser is closed, a `failed` sync_history row with the reason "tiempo máximo excedido" is written, and the cycle goes on with the next lawyer. One Telegram alert is sent per cycle at most.
- **S7 — The remote restart works even when the cycle is stuck.** The check for `estacion_reinicio_solicitado_at` runs as its own scheduled job, every minute and independent of the sync cycle, so a hung sync can no longer block it. When a restart is pending, the job exits the worker process (non-zero exit) so the scheduled task restarts it, and records `estacion_reinicio_hecho_at` first.

## Tasks

- [x] **T5** — S6 + S7: per-lawyer time limit, independent restart check. Scheduler + tests.

- [x] **T1** — S1 + S2: block detection, global pause (`pjud_bloqueo_hasta` goal), Telegram alert, the search skips when tracking is unhealthy. Backend + scraper + scheduler + tests.
- [x] **T2** — S3.1 + S3.2 + S3.3: pacing defaults, modal-only during the search with PDF in the backfill, single search with fallback. Service + scraper + tests.
- [x] **T3** — S4: launcher in the repo, installer from the Mac, docs.
- [ ] **T4** — S5: remove the env overrides on the station (via the S4 installer) after T2 is deployed.

## Log

- **L1 (04/12, Marcelo):** "Dale apenas esto termina, haces todos los cambios de mejora para que todo lo que paso no vuelva a ocurrir"
- **L2 (04/12, Marcelo):** "Pero la idea de hacer el punto 1 es que no demore 3 o 4 dias... a lo mas de 12 a 14 horas... no se si eso es posible?"
- **L3 (04/12 17:11):** search #4 finished `lista`, 230/230 tribunals, 721 causas, after reopening 1 failed tribunal (backup taken first). It ran over the phone hotspot (191.127.233.170) with the pace doubled (120/h, 1000/day) at Marcelo's choice.
- **L4 (04/12):** evidence. The 5G IPs 186.11.48.255, 186.11.98.173 and 181.42.244.101 were all rejected. A human could open "Consulta causas" in the station's Chrome over the phone hotspot. Over the phone, Carla's sync completed at 14:19. Headless probes are rejected even from good IPs, so they are not valid evidence.
- **L5 (04/12):** recommendation pending Marcelo's decision. A second SIM or modem only for the public search, so a block never touches tracking.
- **L6 (07/12):** T2 built. Not verified live: whether PJUD accepts corte "Todos" with the "Todos" tribunal option, and how long the docu token lives. The truncation heuristic treats a count that is a multiple of 100, or rows from a single tribunal, as refused, and then falls back to the per-tribunal loop. The single search only applies to searches over all tribunals.
- **L7 (08/12):** tracking hung from 06:37 to 18:46. Lawyer 16's sync hung right after "Re-auth succeeded", while the other jobs kept running. The remote restart requested at 17:58 was never taken, because its check lives inside the stuck cycle. Marcelo unblocked it from home with instalar-desde-mac.sh.
- **L8 (08/12):** T5 built.
  - **S6:** each unit runs under `asyncio.timeout`. The cancelled unit's own `finally` closes the browser, and that close is now capped at 60 s. The unit's sync_history row is marked `failed` with "tiempo máximo excedido", or a new row is written if there is none.
  - **S7:** the check is the `estacion_reinicio` job (every minute, station only). `aplicar_si_pendiente` is unchanged: it still does the soft reset and commits `hecho_at`. When it returns `reiniciado`, the worker flushes its logs and ends with `os._exit(3)`. `sys.exit` would only end the job, not the process.
  - **In-cycle calls removed:** the cycle no longer runs the restart check. If it kept running it, the cycle could mark a request done without exiting, and the job would then find nothing to do.
  - **Not covered:** a hang that blocks the event loop itself (synchronous code) also stops this job.
- **L9 (09/12):** with 45 min, 11 of 15 lawyer syncs overnight were cut as "tiempo máximo excedido", including normal big carteras (a full civil sync of ~3,000 causas takes over 2 h). Default raised to 180 min, which still stops an 11-hour hang like L7.
- **L10 (10/12):** with search #5 confirming at 90/h, tracking runs kept ending `partial` ("3 consecutive per-case timeouts"). Marcelo: "Si dale". The S2 gate now also counts partial runs cut by per-case timeouts, so the background confirmation yields to tracking.
