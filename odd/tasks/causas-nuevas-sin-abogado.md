# Causas nuevas sin abogado demandado

Once a day, the station searches PJUD's public consulta unificada (as Invitado, "Búsqueda por Fecha") for new civil causas.
It keeps C causas whose demandado has no lawyer, and stores ROL, tribunal, carátula and the demand's text. The team sees them on a page reached through a secret link, without logging in.
Backend: segal-case-tracker, branch `feat/causas-nuevas-sin-abogado`. Front: segal-deudores-web.

## Specs

- **S1 — Date search, civil only.**
  - The scraper takes a desde/hasta date range, competencia Civil, and a tribunal. It runs the public "Búsqueda por Fecha" of oficinajudicialvirtual.pjud.cl as Invitado.
  - Scope: the civil tribunals of the Corte de Santiago and the Corte de San Miguel (Marcelo: "Solo Santiago y San Miguel (recomendado)"). The tribunal list must be extendable later without a code change.
  - Quote: "La idea es poder enviar una fecha desde y hasta, solo civil y que pueda escocger el tribunal, y todas las cortes."
- **S2 — Once a day, previous business day.**
  - The daily run searches the previous business day, using the existing business-day calendar.
  - Marcelo chose "El día hábil anterior (recomendado)".
  - Quote: "Esto se haria una vez al dia".
- **S3 — Only C roles.** Results whose ROL does not start with "C" are discarded. Quote: "A nosotros solo nos sirven los roles que empiezan con la letra C."
- **S4 — No lawyer for the demandado.**
  - For each C result, the scraper opens the detail (the lupa) and reads the Litigantes tab.
  - The causa is kept only if no litigante is a lawyer of the demandado side (see L8 for the exact codes).
  - Quote: "vas a Litigantes para ver que Litigante no tenga abogado demandado, porque si no eso quiere decir que tiene a alguien que lo defienda".
- **S5 — What is stored.**
  - For each kept causa: ROL, tribunal, carátula, and the extracted text of the demand.
  - The demand PDF is read but never stored. Marcelo: "Texto completo extraído (recomendado)".
  - Quote: "dentro del modal se extrae el ROL, tribunal , Caratula y descargar el texto de la demanda, o mas que descargar leer eso ya que como es de uso publico.. seria ocupar espacio de mas".
  - The same causa (ROL + tribunal) is never stored twice.
- **S6 — Page without login, secret link.**
  - A page lists the causas found each day, with the date, ROL, tribunal, carátula and a way to read the demand text.
  - It is reached through a long secret link, without logging in. Marcelo chose "Link secreto sin sesión" after being told anyone holding the link sees the data.
  - An admin can rotate the link, which invalidates the old one.
  - The page is not indexable (noindex) and only lists what the link grants.
- **S7 — PJUD footprint.**
  - Every request goes out from the station, through the egress guard (5G allow-list) and the PJUD pacing/rate limiter.
  - Every request is counted in `pjud_request_counts` under its own kind.
  - A daily cap on detail and document reads stops the run cleanly when reached; the remainder waits for the next run.
  - The run skips the 03:30–04:30 window, like incorporation.

- **S8 — Search on request from the page (replaces the daily run of S2).**
  - Quote (L12): "la idea es que en esta pantalla se puedan ingresar los parametros para la busqueda... se ingresan los parametros de busqueda y el scrape toma esos datos para buscar y traer los datos".
  - Quote (L13): "esos parametros que se ingresaran desde esa pantalla.. seran los que debe usar el scrape para extraer la data.. entonces que demore lo que demore.. debe salir un mensaje que cuando este listo se desplegara lo encontrado".
  - On the public page (same secret link, no login), the user enters desde/hasta and the tribunales, then presses "Buscar". The station runs exactly that search; there is no automatic daily run.
  - While it runs, the page shows a message with the progress ("X de Y tribunales"). When it ends, the page shows the causas found by that search.
- **S9 — Dates.** Desde and hasta are chosen with date pickers. Quote: "esos calendarios deben ser datepicker y solo se puede hasta 1 mes , no mas".
  - The range can be at most 1 month (31 days, both ends included). Hasta must be on or after desde, and not in the future.
  - Errors: `"La fecha hasta debe ser igual o posterior a desde."`, `"El rango máximo es de 1 mes."`, `"La fecha hasta no puede ser futura."`.
- **S10 — Tribunales.** Quotes: "que se puedan escoger los tribunales"; "Puede ser cualquier tribunal o todos.. y en la corte siempre son todos".
  - Any civil tribunal of the country (about 230), one or several, or "Todos". The corte is always "Todos".
  - Errors: `"Elige al menos un tribunal."`, `"Tribunal no válido: <valor>"`.
  - The tribunal catalogue (PJUD value, name) is read from the public page by the station and kept in the DB.
- **S11 — Big searches.** Marcelo chose "Se completan en varios días (recomendado)": no tribunal limit. The search continues day after day under the daily cap of 150 modal opens; the page shows the progress.
- **S12 — One at a time.** Marcelo chose "Una búsqueda en curso a la vez (recomendado)". While a search is pending or running, a new one is rejected: 409 `"Ya hay una búsqueda en curso. Espera a que termine."`.

- **S13 — Faster pickup.** Marcelo chose "Revisar cada 5 minutos (recomendado)".
  - The station checks for a pending search every 5 minutes, independently of the lawyer units, in its own browser.
  - It keeps the same process-wide PJUD pacing and never runs two public searches at once.
- **S14 — Reuse what was already consulted.** Marcelo chose "Sí, así (recomendado)" for:
  1. A tribunal+day fully reviewed and more than 3 days old is closed: a later search reuses the stored result without querying PJUD. More recent days are always queried again.
  2. Every C causa already reviewed, with or without a lawyer, is recorded and never reopened.
  3. A causa without a lawyer is re-checked only if more than 7 days have passed since its last review.
  4. In the results, causas seen for the first time are marked "Nueva".

- **S15 — Visible progress while searching.** Quote (L16): "MEJOREMOS ESTA PANTALLA Y PONGAMOS ALGO QUE ESTA CARGANDO".
  - While pendiente/en_curso, the status card shows: a spinner and a progress bar ("Revisados X de Y tribunales"), the state ("Pendiente de iniciar" / "En curso desde las HH:MM"), "Causas sin abogado encontradas hasta ahora: N", and the causas already found listed below as they arrive (refreshed every 60 s).
- **S16 — Excel export.** Quote (L16): "QUIERO SABER SI ESA BUSQUEDA DE DATOS SE PODRA EXPORTAR A EXCEL CUANDO TERMINE".
  - A "Descargar Excel" button exports every causa of the search: Fecha ingreso, ROL, Tribunal, Carátula, Nueva (Sí/No), Texto de la demanda.
  - The demand text is cut at 32,000 characters to fit an Excel cell.
  - Available when the search is lista. While en_curso, the button exports what was found so far.

- **S17 — Redesigned page (handoff `design_handoff_causas_y_seguimiento`, Pantalla 1).** Implement `Causas nuevas sin abogado.dc.html` and the README, copied to the front repo `odd/design/causas-y-seguimiento/`, with the project's components and conventions:
  - Two blocks: "Consultar al Poder Judicial" and "Resultados". The search status becomes a status line at the foot of the consult block: "Búsqueda del … lista: N causas sin abogado, M sin revisar".
  - Same-style labelled date inputs.
  - Full carátula, wrapped.
  - Dark primary button.
  - Pagination: "Mostrando X–Y de N"; page size 10/25/50; Anterior/Siguiente; page numbers (first, last, current ± 1, "…"; current page dark). Any filter, search, date or size change resets to page 1. The header "N causas" counts the filtered total.
  - Tokens and fonts as in the README.
- **S18 — Nueva / Vista, shared.** Marcelo chose "Compartida (recomendado)".
  - A causa is "Nueva" until anyone opens its demand ("Ver demanda"); after that it is "Vista" for everyone.
  - Segmented filter: Todas / Nuevas / Vistas, each with its count.
- **S19 — Structured demand viewer.** Marcelo chose "Separarlo al guardar (recomendado)" and "Sin RUT (recomendado)".
  - Modal with a fixed header: ROL (mono), tribunal, carátula, "Copiar texto", "Cerrar". The body scrolls.
  - Data grid: procedimiento, materia, ingreso, código del documento.
  - Partes in two columns:
    - demandante(s) with their representantes and abogados (AP./AB. DTE), without RUT;
    - demandado(s) marked "Sin abogado registrado".
  - "Qué solicita": the petitorio as a list ("EN LO PRINCIPAL" and each otrosí with its text).
  - "Texto de la demanda": paragraphs, line-height 1.65, max 72ch, without the PJUD notice ("Recuerda que te puedes comunicar con nosotros… Escanea el código…").
  - "Copiar texto" copies partes + petitorio + texto; a blocked clipboard never breaks the page.
  - `role="dialog"`, `aria-modal`, `aria-labelledby`. The backdrop is a real button. Escape closes, and focus returns to the "Ver demanda" that opened the modal.

- **S20 — Saved searches** (README item 6, handoff updated 30/11 17:17). A block between the consult form and the results.
  - Every search is kept with its results and what was already reviewed. It is shared, since the page has no users.
  - Each row: ingreso range (mono), tribunales (names, or "Todos los tribunales"), when it ran, how many causas it brought, how many are still unreviewed ("Todas revisadas" when 0).
  - "Ver resultados" loads that search into the table: page 1, filters cleared. The one being viewed is marked "VIENDO" on a grey background.
  - "Repetir búsqueda" posts a new search with the same range and tribunales, loads those values into the form, and creates a new entry; older ones are kept. The S12 one-at-a-time 409 still applies.
  - Newest first; 4 shown; "Ver todas (N)" / "Ver menos".
  - The "Resultados" header and the consult status line always say which search is shown: "Viendo la búsqueda del … al … (ejecutada …)".
  - "Buscar" is disabled, with a message, when a date is missing or "Desde" is after "Hasta".
  - No delete and no expiry for now (the design leaves both open).

- **S21 — Robust multi-tribunal search** (L19). A search over many tribunals must really review every tribunal, never hammer PJUD, and never report "lista" when tribunals failed.
  1. Before every tribunal search, close the detail modal left open by the previous causa: hide it, empty it, remove the backdrops and `modal-open`. Then wait until `#btnConConsultaFec` is visible and enabled before clicking.
  2. If the page lost its consulta context (e.g. `accesoConsultaCausas is not defined`, or the form is missing), reload the index and reopen the Búsqueda por Fecha form once, then retry that tribunal once.
  3. Brake: after 3 consecutive failed tribunals, stop this run, keep the search `en_curso`, and resume no earlier than 30 minutes later. Every attempt, failed or not, goes through the PJUD limiter and is counted.
  4. Failed tribunals are recorded, with value and last error, and retried in later runs up to 3 attempts each.
  5. The search becomes `lista` only when every tribunal succeeded. When some tribunals still fail after their attempts, it ends as `incompleta`, with `tribunales_fallidos` (count) exposed in the search object.
  6. The page shows `incompleta` as: "Búsqueda incompleta: N tribunales no se pudieron revisar. Lo encontrado se muestra abajo." plus "Repetir búsqueda".

- **S22 — Slow, gentle pace for public searches** (L20). A requested search may take up to ~12 hours; protecting the PJUD footprint wins over speed.
  1. A pause between tribunals, `PUBLICO_PAUSA_TRIBUNAL_S` (default 60 s), and between detail opens, `PUBLICO_PAUSA_DETALLE_S` (default 20 s), each with ±25 % random jitter.
  2. An hourly budget for public-search PJUD actions (searches + modals + PDFs), `PUBLICO_MAX_ACCIONES_HORA` (default 60). When it is spent, the run stops, the search stays `en_curso`, and it resumes in the next hour.
  3. Rough expectation, for the UI copy only: 1 day × all tribunals ≈ 7 h; 1 tribunal × 1 month ≈ 1–2 h.
  4. The progress card says: "Para cuidar el acceso al Poder Judicial, la búsqueda avanza despacio (puede tardar hasta 12 horas)."

- **S23 — Show a paused search as paused** (L21). The search object exposes `pausa_hasta` (naive UTC, or null).
  - While `en_curso` with `pausa_hasta` in the future, the progress card shows "En pausa hasta las HH:MM" (today) or "En pausa hasta mañana HH:MM" / "En pausa hasta el dd/mm HH:MM", in local time, instead of "En curso desde las …".
  - The saved-searches chip reads "En pausa" instead of "En curso".

- **S24 — Excel columns requested by the firm** (L22). The export (`GET /{token}/export`) has exactly these columns, in this order: `Rut Demandado`, `Nombre Demandado`, `Rut Demandante`, `Nombre Demandante`, `URL PDF`, `Monto`, `Rol`, `Tribunal`, `Fecha` (fecha de ingreso, dd/mm/aaaa). Several parties of the same role are joined with " / " in the same order in both RUT and name columns.
  - **S24.1 RUT, Excel only, behind a switch.** When a causa is saved (and on backfill) the RUT of each party is stored with its name and role. RUTs are never returned by the screen endpoints. The export fills the two RUT columns only while the DB goal/setting `demandas_publicas_rut_en_excel` is 1; otherwise the columns exist but stay empty. Default absent = off (waiting for Carla's confirmation on data use). This replaces the earlier "never store RUT" rule for parties only.
  - **S24.2 PDF link without storing the PDF.** Store only the PJUD token used to open the demand (the `valorEncTxtDmda` value posted to `docu.php`), never the PDF. `URL PDF` = `<public front/API base>/api/v1/publico/demandas/{link_token}/pdf/{demanda_id}`. That endpoint (no login, same secret link check, 404 "Link no válido." otherwise, noindex/no-store) returns a small HTML page that auto-submits a POST form to the PJUD `docu.php` URL with the stored token, from the user's own browser (our server makes no PJUD request). If no token is stored, the cell is empty. Whether the token expires is verified by hand (open the link today and tomorrow); if it fails, Marcelo is asked again (store PDF / drop column).
  - **S24.3 Monto.** Parsed at save from the demand text: the main amount claimed ("la suma de $ 1.234.567" or similar, CLP). Exported as a number. Empty if not found; never guessed.
  - **S24.4 Backfill of causas already saved.** The station completes RUT, PJUD token and monto for saved causas that lack them, re-opening each in PJUD, counted inside the hourly action budget (S22) and after the active search's own work; resumable; idempotent.

- **S25 — Daily cap shows as a pause** (L23). When a search stops because the daily cap of modal/PDF reads (`PUBLICO_FECHA_MAX_DETALLES`) is spent, it stays `en_curso` and `pausa_hasta` is set to the next 00:00 Chile time (stored naive UTC, like the hourly pause). The page then reads "En pausa hasta mañana 00:00" (S23) instead of "En curso". Not a failure; tribunal not marked failed; it resumes on its own after midnight.

- **S27 — Store the demand PDF so the Excel link always opens** (L25). Measured 07/12: the PJUD token behind a demand PDF expires 1 hour after it is issued, so S24.2's link to PJUD always arrives expired. This rule replaces S24.2, and the old "never store the PDF" rule no longer applies to demand PDFs.
  - **S27.1 Read inline, store privately.** During a search, each causa sin abogado is opened (the modal) and its demand PDF is read right away, inside the token's hour. This replaces S3.2 of estacion-resiliencia for this feature. The PDF is uploaded through the existing storage service (GCS bucket in prod) under `demandas-publicas/<demanda_id>.pdf`, and the row keeps its storage key. Text, structure and monto are parsed as before.
  - **S27.2 Link.** `URL PDF` = `<public base>/api/v1/publico/demandas/{link_token}/pdf/{demanda_id}`. That endpoint (no login, same secret-link check, noindex/no-store) returns the stored PDF (`application/pdf`, inline) when it exists. Otherwise, and for a bad link, it returns 404 "Link no válido.". No PJUD request is made from our server. The export fills `URL PDF` only when the PDF is stored.
  - **S27.3 Retention.** PDFs under `demandas-publicas/` are deleted automatically after 90 days (bucket lifecycle rule). After that the link gives 404 and the rest of the row stays.
  - **S27.4 Complete saved causas.** The station's backfill completes causas that lack RUT/parties or a stored PDF. It re-opens the modal (search of tribunal + day, reused for the run, then the modal) and reads the PDF immediately with the fresh token, inside the hourly budget, only when no search has work. A causa that PJUD no longer returns, or whose PDF is not readable, is marked and never retried.
  - **S27.5** Time for a full day (230 tribunals): about 18–20 h at 90 actions/hour, accepted by Marcelo (L25).

- **S28 — List first, confirm later** (L26). A search has two phases.
  - **S28.1 Listing phase.** One date-range search per tribunal over the whole range; for the corte "Todos" case try the single search first (T2). Every C causa returned is saved right away as a candidate with ROL, tribunal, fecha de ingreso and carátula (parties parsed from the carátula when possible), state `por_confirmar`. Listing cost is about 230 actions per month-range, so a full month is listed in about 3 hours. The search's progress card counts tribunals listed; the result list and the Excel include `por_confirmar` rows.
  - **S28.2 Confirmation phase.** In the background, each `por_confirmar` causa is opened (modal) and its PDF read and stored right away (S27). It becomes `confirmada_sin_abogado` (kept) or `con_abogado` (hidden from results and Excel, kept in DB as reviewed). A causa PJUD no longer returns stays `por_confirmar` with a "no disponible" marker and is never retried. The confirmation runs inside the hourly budget (S22/S3.1), after the listing of any active search, and never while tracking is unhealthy (T1 S2).
  - **S28.3 Priority.** Confirmation order: causas of tribunals or demandantes the user marked as priority on the search (optional fields `prioridad_tribunales`, `prioridad_demandantes` as text match on the carátula), then newest fecha de ingreso first. The user can change priorities on a running search.
  - **S28.4 Screen.** Each result shows "Confirmada sin abogado" or "Por confirmar". A filter `estado_confirmacion` (todas / confirmadas / por confirmar), counts per state on the card, and the Excel gains a column `Estado` with the same wording. Causas `con_abogado` never appear.
  - **S28.5 Pace bug.** On 09/12, search #5 advanced at about 10 actions/hour instead of 90. Find the cause and fix it (scheduler gating, overlap with tracking, or pauses). Pace must reach the configured budget when tracking is healthy.

- **S29 — Confirm without the PDF; PDF on request** (L29). Supersedes S27.1/S28.2 for the PDF part.
  - **S29.1** The confirmation opens each causa once (the modal) and does NOT read the PDF. It stores parties with RUT, the token and procedimiento/materia when the modal shows them. texto, structure, monto and pdf_storage_key stay empty. One PJUD action per causa instead of two.
  - **S29.2** Request a PDF: `POST /api/v1/publico/demandas/{token}/{demanda_id}/pdf/solicitar`. Same secret-link check and headers, 404 "Link no válido." for a bad link, an unknown id or a con_abogado causa. It sets `pdf_solicitado_at` (new column, migration 103) when no PDF is stored yet, is idempotent, and answers 202 with `{pdf_estado}`.
  - **S29.3** Queue order: requested PDFs first, oldest request first. For each one the station searches tribunal+day, opens the modal and reads + stores the PDF right away (S27 code), then parses text, structure and monto. Next comes the confirmation of por_confirmar causas (S28 priorities). Both run inside the hourly budget and the tracking-health gate. An unreadable PDF is marked `""` after its one retry, and the request is cleared.
  - **S29.4** Each item carries `pdf_estado`: "disponible" (stored), "pedido" (requested, not yet stored), "no_disponible" (marked unreadable) or null (not requested). The export's URL PDF and Monto stay filled only when available.
  - **S29.5** Screen: a confirmed causa without a PDF shows a "Traer PDF" button. After a click it reads "PDF en camino", and "Ver PDF" once it is available. A small line on the card: "PDF pedidos en camino: N".

- S30 — Automatic PDF after confirmation (Carlos 14/12: "si descargo el excel no aparece la url", "la mitad sin rut demandado", "descargar el PDF y pasarlo por el extractor"; Marcelo chose option A).
  - S30.1 Every causa in state `confirmada_sin_abogado` without a stored PDF (`pdf_storage_key` NULL) enters an automatic background PDF queue. It covers existing rows (backfill) and new ones.
  - S30.2 The queue downloads the PDF, stores it (S27 path) and runs the existing extractor (texto_demanda, monto, petitorio, partes_rut when missing).
  - S30.3 Priority, highest first: tracking > confirmation of `por_confirmar` > manual "Traer PDF" requests (S29) > this automatic queue. The queue never runs while confirmations are pending. Inside the queue, priority tribunals and demandantes (S28) go first, then the newest `fecha_ingreso`. It stays inside the hourly ledger and the PJUD block pause.
  - S30.4 A causa whose PDF fails is retried later with a backoff. It never blocks the queue.
  - S30.5 The Excel fills the PDF link column as soon as the PDF is stored (existing rule). It stays empty for rows without one.

- S31 — Excel in the extractor's format. Carlos via Marcelo, 14/12: "para hacerlo mas rapido y se entienda, este excel es el que debe entregar. direccion - comuna y materia no". The reference file is ListadoPdfs_2026-10-02.xlsx: sheet "Listado", one row per causa, 3,997 rows, all values as text.
  - S31.1 The export has exactly these columns, in this order: `RUT DEMANDADO`, `DV DEMANDADO`, `NOMBRE DEMANDADO`, `RUT DEMANDANTE`, `NOMBRE DEMANDANTE`, `URL PDF`, `MONTO`. Sheet name `Listado`. There are no other columns (no dirección, comuna, materia, ROL, tribunal, carátula, fecha).
  - S31.2 `RUT DEMANDADO` holds only the digits without dots or check digit (e.g. `12345678`); `DV DEMANDADO` holds the check digit, uppercase (`K` or a digit). `RUT DEMANDANTE` holds digits plus check digit joined, with no dots or dash (e.g. `907430006`). Every cell is text.
  - S31.3 One row per causa, using the first demandado and the first demandante of the causa. An unknown party leaves its cells empty.
  - S31.4 `URL PDF` is the stored-PDF link (S27). It is empty when no PDF is stored. `MONTO` holds only digits as text, and is `0` when unknown.
  - S31.5 The screen filters (#517) and the RUT switch (`demandas_publicas_rut_en_excel`) keep applying. With the switch off, the RUT columns are present but empty.

- S32 — One search at a time, complete (Marcelo chose option A, 15/12).
  - S32.1 The station works on ONE search at a time: the "active search". For every causa of that search, it runs the confirmation, and then the PDF plus extractor when the causa is confirmed sin abogado. Only then does it move to the next search. Causas of other searches are neither confirmed nor downloaded while the active search has work left. Tracking keeps priority over everything (S30.3), as do manual "Traer PDF" requests (S29) from any search.
  - S32.2 (rewritten 15/12, L38) Inside the active search, first EVERY causa is confirmed: the detail/modal, which gives the RUTs and the sin-abogado result. Only after the active search has no por_confirmar rows left are the PDF and extractor downloaded for its confirmada_sin_abogado rows. Only then does the station move to the next search. Reason: the RUTs for a whole month must be ready in about 1 day; the PDF is secondary. S28 priorities (tribunales/demandantes) and then the newest `fecha_ingreso` decide the order inside each phase.
  - S32.3 The active search is chosen in this order: (a) one explicitly chosen through the secret link (new endpoint `PUT /{token}/busquedas/{id}/activa`); otherwise (b) the oldest search that still has work. "Has work" means it has rows por_confirmar, or rows confirmada_sin_abogado with no PDF that are not in backoff. Listing (the tribunal search phase) of new searches is not affected.
  - S32.4 A causa whose confirmation fails is backed off with the same schedule as S30.4. It never blocks its search or the queue (fixes verifier A1 on PR #519).
  - S32.5 The search list and detail expose `activa: true/false` and a per-search progress: total, confirmadas, con PDF and pendientes.
  - S32.6 (15/12, L38) An app setting `demandas_publicas_pdf_automatico`, default "1" (on). When it is "0", the automatic PDF step is skipped entirely, and the active search counts as done once every causa is confirmed. Manual "Traer PDF" requests (S29) still work. Management will decide whether PDFs are wanted.

- S33 — Management's plan (Marcelo, 15/12). It supersedes S31's 7-column Excel and S32.2's two phases. S32.1/S32.3/S32.4/S32.6 stay.
  - S33.1 Only causas whose ROL starts with "C-" belong to a search. New listings store only C- rows. For existing searches, every other letter (E-, V-, …) is excluded from the Excel, the ZIP, the queue and the progress counts. The date range stays limited to 1 month at most.
  - S33.2 The Excel has exactly these columns, in this order: `ROL`, `FECHA`, `CARATULADO`, `TRIBUNAL`. Sheet `Listado`, one row per C causa of the search, every cell text, `FECHA` as dd/mm/yyyy. It contains no RUT or any other personal column. The screen filters (#517) still apply to the Excel button.
  - S33.3 The station opens each C causa of the active search once and downloads its "Texto Demanda" PDF right away in the same pass (1 modal + 1 PDF), for EVERY C causa, with or without a lawyer. The abogado result the modal already gives is still stored. The PDF is kept in the existing private storage (S27). It is not sent anywhere else. A causa with no Texto Demanda document is marked and skipped, and never blocks the queue (S32.4 backoff).
  - S33.4 ZIP per search. Through the secret link, a "Descargar ZIP" action asks the server to build, in the background, one ZIP of that search's stored PDFs, named `<ROL>_<TRIBUNAL>.pdf` (sanitized and unique), plus `listado.xlsx` with the S33.2 Excel. The ZIP is stored privately. The link shows its state (preparing, ready with size and date, or failed), and once it is ready it downloads only through the secret link. Building it again replaces the old one. Expected size is about 4,600 PDFs × ~140 KB.
  - S33.5 Uploading the ZIP to Sysgal's extractor is done by hand by the firm. Not automated now.

- S34 — Listing a new search must not stop the active search's PDF work.
  - S34.1 In each station run, a pending listing (a new search) and the active search's per-causa work (S33.3) share the hour. Listing may use at most `PUBLICO_LISTADO_MAX_ACCIONES_HORA` (default 40) of the hourly budget. Its 60 s pause between tribunals is not wasted: while the listing waits, the run works the active search with the rest of the budget. Simpler acceptable implementation: alternate within a run, one listing tribunal followed by active-search passes until ~60 s have elapsed, then the next tribunal.
  - S34.2 The active search never waits for a listing to finish. A listing never waits for the active search to finish.
  - S34.3 Tracking priority, the PJUD pause, the 180/h total cap, the tracking-health gate and the 03:30–04:30 window stay as they are.

- S35 — Faster per-causa work inside the active search (Marcelo chose this, 16/12).
  - S35.1 Inside the active search, the per-causa queue is ordered so that causas of the same tribunal are consecutive. Order: S28 priorities first, then tribunal, then newest `fecha_ingreso`. A tribunal's search answer is reused for all of its causas while it is fresh (VIGENCIA_BUSQUEDA), so a pass costs about 2 PJUD actions instead of 3.
  - S35.2 The pause before each modal drops from 20 s to 10 s (same ±25% jitter). The 180/h total cap, the listing share, the PJUD block brake and tracking priority stay as they are.

## Tasks

- [x] **T35** — S35.1–S35.2: per-tribunal queue order with search reuse, modal pause 10 s, tests.

- [x] **T34** — S34.1–S34.3: listing and active-search work share each run/hour, listing capped, tests.

- [x] **T33a** — S33.1–S33.4 backend: C-only, 4-column Excel, one-pass modal+PDF for every C causa, background ZIP per search with status and download, tests.
- [ ] **T33b** — S33.4 front: Descargar ZIP button with its state, Excel from the new 4 columns.

- [x] **T32** — S32.1–S32.6 backend: single active search worked end to end (confirm every causa, then the PDFs), selection endpoint, confirmation backoff, progress fields, automatic PDF switch, tests.

- [x] **T31** — S31.1–S31.5 backend: export in the extractor's 7-column format, tests.

- [x] **T30** — S30.1–S30.5 backend: automatic PDF queue after confirmation (lowest priority), backfill of existing confirmed rows, retry backoff, tests.

- [x] **T29a** — S29.1–S29.4 backend: migration 103, confirmation without the PDF, request endpoint, queue order, pdf_estado, tests.
- [ ] **T29b** — S29.5 front: Traer PDF / PDF en camino / Ver PDF, card count, tests.

- [x] **T28a** — S28.1, S28.2, S28.3 (backend fields), S28.5: backend two-phase search, confirmation queue with priorities, pace fix. Migration, service, API, tests.
- [ ] **T28b** — S28.3 (screen), S28.4: front state labels, filter, counts, priority fields, Excel column.

- [x] **T27** — S27: migration (PDF storage key), inline PDF read + upload, /pdf serves the stored PDF, export link only when stored, backfill re-open + PDF, tests.

- [ ] **T25** — S25: set `pausa_hasta` to next Chile midnight when the daily detail cap stops a search; tests.

- [ ] **T24** — S24.1–S24.4 backend: migration 099 (party RUTs, PJUD doc token, monto), capture at save, monto parser, export 9 columns with RUT switch, public `/pdf/{id}` auto-POST page, station backfill inside the S22 budget.

| ID | Specs | Route | Commit |
|----|-------|-------|--------|
| T0 | S1, S3–S5 | parent, live capture with Playwright from Marcelo's home IP (L7) | done 27/11 |
| T1 | S1–S5, S7 | worker, backend scraper + daily job, built on T0 fixtures (after T0) | |
| T2 | S5 (storage), S6 (API) | worker, backend: migration 094, models, public + admin endpoints | 7764daf |
| T3 | S6 (UI) | worker, front: public page + admin link card | front 68b3854 |
| T4 | S8–S12 (backend) | worker, backend: migration 095, request endpoints, station processor replacing the daily run, tribunal catalogue | |
| T5 | S8–S12 (UI) | worker, front: search form (date pickers, tribunal multi-select with "Todos"), progress message, results of the search | |

| T6 | S13, S14 (backend) | worker, backend: migration 096 revision cache, 5-min station job, `nueva` flag | |
| T7 | S14.4 (UI) | worker, front: "Nueva" pill in the results | |

| T8 | S15, S16 (backend) | worker, backend: `iniciada_at` on the search object; `GET /api/v1/publico/demandas/{token}/export?busqueda_id=N` → `{ items: [{ fecha_ingreso, rol, tribunal, caratulado, nueva, texto_demanda }] }`, every item of that search, no paging, ordered by fecha_ingreso desc then rol; same token/404/noindex/no-store rules; route allow-listed in `PROCURADOR_ALLOWED` | |
| T9 | S15, S16 (UI) | worker, front: progress card + partial results + Excel button (existing `exportRowsToExcel`) | |

| T10 | S17–S19 (backend) | worker, backend: migration 097, station parse, backfill script, API contract below | |
| T11 | S17–S19 (UI) | worker, front: redesign per the handoff | |

| T12 | S21 (backend) | worker, backend: driver modal cleanup, page recovery, brake, failed-tribunal retries, `incompleta`, a reopen script for searches #2–#4 | |
| T13 | S21.6 (UI) | worker, front: `incompleta` state | |

### Visor contract (T10 ↔ T11)

- Migration 097 adds to `pjud_demandas_publicas`: `procedimiento`, `materia`, `documento_codigo` (text, nullable), `petitorio` (JSON list of `{titulo, texto}`), `vista_at` (timestamp, nullable).
- `GET /api/v1/publico/demandas/{token}`:
  - Items gain `vista: bool`.
  - New optional `estado=nuevas|vistas` filter (nuevas = `vista_at` null).
  - The response gains `conteos: {todas, nuevas, vistas}`. The counts apply every other filter except `estado`.
  - `per_page` accepts 10, 25 and 50.
  - `total` = filtered total.
- `GET /api/v1/publico/demandas/{token}/{id}` gains:
  - `procedimiento`, `materia`, `documento_codigo`, `fecha_ingreso`;
  - `partes: {demandantes: [{nombre, persona}], representantes: [{tipo: "AB"|"AP", nombre}], demandados: [{nombre, persona}]}`, derived from the stored litigantes (DTE. / AB.DTE / AP.DTE / DDO.), never with RUT;
  - `petitorio: [{titulo, texto}]`;
  - `texto_demanda` without the PJUD notice;
  - `vista: bool`.
- `POST /api/v1/publico/demandas/{token}/{id}/vista` → 204. It sets `vista_at` only if null, so the first opener wins. Same token, 404 and headers rules. Allow-listed in `PROCURADOR_ALLOWED`.
- The search object gains `sin_revisar` = linked causas with `vista_at` null.
- Station: the modal parse also stores `Proc.` → procedimiento. Materia and documento_codigo come from the modal or the demand text when present, else null. The petitorio is split from the demand text at save time.
- `GET /api/v1/publico/demandas/{token}/busquedas` → `{ items: [busqueda objects + `tribunales_nombres: [str]` (from the catalogue; `["Todos los tribunales"]` for todos)] }`, newest first, all of them (no delete). Same token, 404 and headers rules; allow-listed.
- `scripts/backfill_demandas_estructura.py --dry-run|--apply`: fills procedimiento/materia/petitorio and cleans the text for the existing rows from what is stored, with no PJUD call.

### Cache contract (T6 ↔ T7)

- `GET /api/v1/publico/demandas/{token}?busqueda_id=N` items gain `nueva: bool`. It is true when that search is the first to find the causa: the demanda was stored by it, i.e. `encontrada_at` ≥ the search's `creada_at`.
- Without `busqueda_id`, `nueva` is false.
- Migration 096:
  - `pjud_tribunal_dia_revisado` (tribunal value, fecha, revisado_at, UNIQUE pair): written only when the whole day was processed without hitting the cap.
  - `pjud_causas_revisadas` (rol, tribunal, tiene_abogado bool, revisada_at, demanda_id nullable FK pjud_demandas_publicas, UNIQUE rol+tribunal).

### On-request search contract (T4 ↔ T5)

- Migration 095:
  - `pjud_busquedas` (id, desde, hasta, tribunales JSON list of PJUD values or `["todos"]`, estado `pendiente|en_curso|lista|fallida`, tribunales_total, tribunales_revisados, encontradas, guardadas, ultimo_error, creada_at, iniciada_at, terminada_at).
  - `pjud_busqueda_demandas` (busqueda_id, demanda_id, UNIQUE pair). A causa already stored by an earlier search is linked, never reopened.
  - `pjud_tribunales_publicos` (value unique, nombre, actualizado_at): civil tribunals catalogue.
- `GET /api/v1/publico/demandas/{token}/tribunales` → `{ items: [{ value, nombre }], actualizado_at }`, sorted by nombre.
- `POST /api/v1/publico/demandas/{token}/busquedas` with body `{ desde: "YYYY-MM-DD", hasta: "YYYY-MM-DD", tribunales: ["259", …] | ["todos"] }`.
  - Success → 201 with the busqueda object.
  - 422 with the S9/S10 messages exactly.
  - 409 with the S12 message.
  - 404 "Link no válido." as the other public routes.
- `GET /api/v1/publico/demandas/{token}/busquedas/actual` → the latest busqueda object, or `null`.
  - Busqueda object: `{ id, desde, hasta, tribunales, estado, tribunales_total, tribunales_revisados, encontradas, guardadas, creada_at, terminada_at }`.
- The existing `GET /api/v1/publico/demandas/{token}` gains the optional `busqueda_id` filter: only the causas linked to that search.
- All public responses keep `noindex` and `no-store`.
- Station:
  - Processes the oldest `pendiente` / `en_curso` busqueda in the frequent station loop (the one that applies the remote reset), with `corteFec`=0 ("Todos") and each chosen tribunal, or every catalogue tribunal for "todos".
  - Keeps the daily modal cap; a search not finished today continues tomorrow from where it stopped.
  - Ends as `lista`, or `fallida` with `ultimo_error`.
  - The automatic daily run (S2) is removed.
  - Refreshes the tribunal catalogue when it is empty or older than 7 days.

### Data + API contract (T1 ↔ T2 ↔ T3)

- Migration 094:
  - `pjud_demandas_publicas`: id, rol, tribunal (name), court_id FK courts nullable, corte, caratulado, fecha_ingreso date, texto_demanda Text nullable, litigantes JSON, encontrada_at. UNIQUE(rol, tribunal).
  - `pjud_busqueda_fecha_runs`: id, fecha date, corte, status (`running|done|partial|failed`), contadores JSON, started_at, finished_at. UNIQUE(fecha, corte).
  - `public_link_tokens`: id, purpose (`demandas_publicas`), token_hash (sha256, unique), created_at, created_by lawyer_id, revoked_at, last_used_at.
- `GET /api/v1/publico/demandas/{token}?desde=YYYY-MM-DD&hasta=YYYY-MM-DD&q=&page=1&per_page=50`, no auth.
  - Returns `{ items: [{ id, rol, tribunal, caratulado, fecha_ingreso, encontrada_at, tiene_texto }], total, page, per_page }`, newest `fecha_ingreso` first.
  - An invalid or revoked token → 404 `{"detail": "Link no válido."}`, the same for both cases.
- `GET /api/v1/publico/demandas/{token}/{id}` → `{ id, rol, tribunal, caratulado, fecha_ingreso, encontrada_at, texto_demanda }`. 404 as above.
- Both public responses carry `X-Robots-Tag: noindex, nofollow` and `Cache-Control: no-store`. The token is never logged.
- Admin (`require_admin`):
  - `GET /api/v1/admin/demandas-publicas/link` → `{ activo, creado_at, last_used_at }`. Never returns the token.
  - `POST` same path → `{ token }`. Creates a new link and revokes the previous one; the token is shown only here.
  - `DELETE` same path → 204, revokes the active link.
- Front public route `/demandas/:token`, outside the login guard.

## Log

- **L1 (27/11, Marcelo, verbatim):** "Che locura.... me han pedido un nuevo scrape pero esta vez es la parte mas publica del PJUD , que seria aqui : [captura 3.57.23 p.m.] La idea es poder enviar una fecha desde y hasta, solo civil y que pueda escocger el tribunal, y todas las cortes. Esto se haria una vez al dia , una vez se haya obtenido los datos como te uestro aca : [captura 3.59.51 p.m.] A nosotros solo nos sirven los roles que empiezan con la letra C. Una vez lo tengas, le haces click a la lupita y los datos que muestra el modal vas a Litigantes para ver que Litigante no tenga abogado demandado, porque si no eso quiere decir que tiene a alguien que lo defienda, y dentro del modal  se extrae el ROL, tribunal , Caratula y descargar el texto de la demanda, o mas que descargar leer eso ya que como es de uso publico.. seria ocupar espacio de mas... me explico? Se entiende lo que se quiere hacer?"
- **L2 (decisions):**
  - Tribunales: "Solo Santiago y San Miguel (recomendado)".
  - Demanda: "Texto completo extraído (recomendado)".
  - Ventana: "El día hábil anterior (recomendado)".
- **L3 (Marcelo, verbatim, on where to see results):** "Quizas hacer una pantalla dentro del sistema pero sin que se incie sesion.. se entiende? que solamente las personas que lo van a usar lo hagan.. porque lo otro seria hacer un ejecutable de Pyhton o no?"
  - Follow-up choice: "Link secreto sin sesión".
- **L5 (decision, parent):** the daily run covers every calendar day since the last successful run up to yesterday, so a Monday run also covers the weekend and no ingress day is skipped. This meets "el día hábil anterior" without gaps.
- **L6 (code map):** reuse `civil.py` consulta (`_consulta_fetch_modal`, `_parse_litigantes_table` :767, `_parse_search_results_html` ~:1360, `download_document` :918), `pdf_text.extraer_texto_pdf`, `pjud_action_limiter(kind).acquire()` (counts metrics), `egress_allowed`, the `_maybe_run_sysgal_incorporacion` / `_maybe_sync_sysgal_cuotas` scheduler patterns, `courts.pjud_corte`, and the `hito_form_links` / `sysgal_api_keys` token patterns.
  - Unknowns that need live HTML (T0): the date-search POST fields, tribunal iteration, results paging, reCAPTCHA for Invitado, how the demandado's lawyer appears in Litigantes, and how the demand document is linked.
- **L7 (T0 live capture, 27/11, Playwright from Marcelo's home IP as Invitado; raw files in `~/segal-diag/pjud_pub/`, outside the repo, contain real personal data, never commit them):**
  - Navigation: `indexN.php` → `accesoConsultaCausas()` → tab "Búsqueda por Fecha" (`#formConsultaFec`) → `#fecCompetencia`=3 → `#corteFec` (90 = C.A. de Santiago, 91 = C.A. de San Miguel; 0 = Todos) → `#fecTribunal` (loaded per corte, e.g. 259 = 1º Juzgado Civil de Santiago; 33 options for Santiago incl. 2 placeholders) → `#fecDesde` / `#fecHasta` `dd/mm/yyyy` (readonly datepickers, set with jQuery `.val()`) → click `#btnConConsultaFec`.
  - The form carries a reCAPTCHA v3 token (`g-recaptcha-response-fecha`, `action=validate_captcha_fecha`) generated by the page. The scraper must drive the real UI and click Buscar, never replay a raw POST.
  - The page then POSTs `ADIR_871/civil/consultaFechaCivil.php` (`fecDesde, fecHasta, fecCompetencia=3, fecTribunal, corteFec`).
  - The response is bare `<tr>` rows: lupa `detalleCausaCivil('<JWT, ~30 min>')`, Rol (`C-15839-2026`, also `E-967-2026`), Fecha `dd/mm/yyyy`, Caratulado, Tribunal. All rows come in one response; paging is client-side.
  - Volume: 1º Civil de Santiago 03–26/11/2026 = 75 rows, 21 of them C (about 1 C per day per court).
  - Modal `#modalDetalleCivil`: tabs Historia, Litigantes, Notificaciones, Escritos por Resolver, Exhortos. The Litigantes table has the columns `Participante | Rut | Persona | Nombre o Razón Social`.
    - Codes seen: `DTE.`, `AB.DTE`, `AP.DTE`, `DDO.`, `AB.DDO` (e.g. "… (Sin Acreditacion)"), `DDOR.` (debtor in a concursal case).
  - Demand text: a form posting to `ADIR_871/civil/documentos/docu.php` with input `valorEncTxtDmda`. The POST returns `application/pdf` (229 KB); `extraer_texto_pdf` gave 20,106 chars.
- **L8 (decision, parent; told to Marcelo):** S4 "sin abogado demandado" = the causa has at least one `DDO.` litigante and no litigante whose code starts with `AB.DDO` or `AP.DDO`. Causas without a `DDO.` (e.g. a voluntary liquidation with only a `DDOR.` / solicitante) are not kept.
- **L9 (decision, parent, after T1 first pass):** the daily cap counts every modal opened in the Chile day, across runs and restarts. The days searched for a corte are every day in the last 7 days up to yesterday that has no `done` run, and never earlier than the first run recorded for that corte; the first run searches yesterday only. This refines L5: a `partial` or `failed` day is retried, and a weekend is still caught up.
- **L10 (live smoke, 27/11):** the driver was run from the Mac against the real page (1º Civil de Santiago, 25–26/11): 31 Santiago tribunals listed, 6 rows / 2 C, both modals parsed (codes AB.DDO, AP.DDO, DDOR.), demand PDFs read (12,469 and 20,106 chars). Two driver fixes came out of it: open the detail by calling the page's `detalleCausaCivil(token)` after hiding and emptying the previous modal (a shown modal intercepted the lupa click), and clear `#fecTribunal` before choosing the corte (Civil preloads all 230 civil courts of the country).
- **L11 (first prod run, 30/11, station via 5G 181.42.38.231):** San Miguel (91) for 29/11: 2 rows, 0 C, `done`. Santiago (90) for 29/11: 1 C (had a lawyer), then the run stayed `running` ~14 min and ended `failed` with 0 saved and `errores` 0, so the failures were in the searches, which are only logged on the station.
  - Likely cause (parent's reading of the driver): `buscar` re-selects `#corteFec` for every tribunal and then waits for `#fecTribunal` to have >2 options. The previous options are still there, so the wait passes at once; the tribunal is selected before the corte's ajax reload finishes, the reload resets it, the page's own validation stops the submit, and `expect_response` times out after 60 s. 31 tribunals × 60 s ≈ the 14 min seen.
  - The single-tribunal live smoke (L10) could not hit this.
- **L12 (30/11, Marcelo, verbatim):** "Si tienes razon.. puede entrar sin loguearme... la idea es que en esta pantalla se puedan ingresar los parametros para la busqueda... se entiende? Es decir se ingresan los parametros de busqueda y el scrape toma esos datos para buscar y traer los datos .. me explico? [captura 11.17.32 a.m.] Es mas esos calendarios deben ser datepicker y solo se puede hasta 1 mes , no mas y que se puedan escoger los tribunales"
- **L13 (30/11, decisions):**
  - Automático → "La idea es que esos parametros que se ingresaran desde esa pantalla.. seran los que debe usar el scrape para extraer la data.. entonces que demore lo que demore.. debe salir un mensaje que cuando este listo se desplegara lo encontrado.. se entiende?" (read as: on request only, no daily run).
  - Tribunales → "Puede ser cualquier tribunal o todos.. y en la corte siempre son todos".
  - Volumen → "Se completan en varios días (recomendado)".
  - Quién busca → "Una búsqueda en curso a la vez (recomendado)".
- **L14 (T4 decisions, 30/11):**
  - `pjud_busquedas` also keeps `busquedas_ok` and `busquedas_fallidas` (not exposed by the API) so `fallida` can be decided across resumed days.
  - `encontradas` = C causas without a defendant lawyer linked to the search (stored now or before). `guardadas` = only the ones newly stored by it. The page shows `encontradas`.
  - `["todos", "259"]` → 422 "Tribunal no válido: todos".
  - A failed tribunal-catalogue refresh is retried at most once per hour (`_catalogo_fallo_at`), never on every station loop.
- **L15 (30/11, Marcelo, verbatim):** "Cuando ira a tomar esa solicitud y la hara? ya que igual es una solicitud super corta... entonces tambien me surgen dudas sobre quizas estar consultando cuando se puedan repetir las fechas y los datos.. es decir cachear los datos y para futuras consultas.. mostrar lo nuevo que aparece o algo asi.. para optimizar esto... igual estoy abierto a sugerencias"
  - Answers: "Revisar cada 5 minutos (recomendado)"; "Sí, así (recomendado)".
  - The first real search, #1, was created 15:37 (1º Civil Santiago, 01/06/2026) and waited in `pendiente` behind the current lawyer unit.
- **L16 (30/11 16:53, Marcelo, verbatim):** "PERO ENTONCES MEJOREMOS ESTA PANTALLA Y PONGAMOS ALGO QUE ESTA CARGANDO Y TODA ESA MIERDA : [captura 4.52.20 p.m.] TAMBIEN QUIERO SABER SI ESA BUSQUEDA DE DATOS SE PODRA EXPORTAR A EXCEL CUANDO TERMINE"
  - Context: search #1 started 16:42, after Marcelo ran Segal-Worker-Restart by hand. The remote reset does NOT update the code; only the 04:00 Segal-Worker-Restart task does.
- **L17 (30/11, Marcelo, verbatim):** "MIRA AQUI TENGO UN NUEVO DISENIO PARA ESTA PAGINA QUE CONSTRUIMOS : /Users/marcelo/Downloads/design_handoff_causas_y_seguimiento/README.md"
  - Answers: "Separarlo al guardar (recomendado)"; "Sin RUT (recomendado)"; "Compartida (recomendado)".
  - Screens 2 (Seguimiento prioritario) and 3 (Tarjeta de causa) come after screen 1.
- **L18 (30/11 17:29, Marcelo, verbatim):** "MIRA AAQUI TENGO ESTE NUEVO DISENIO DE UNAS COSAS : /Users/marcelo/Downloads/design_handoff_causas_y_seguimiento/README.md" → the README added item 6, "Búsquedas guardadas" (S20), and the screen 1 .dc.html changed; screens 2 and 3 are unchanged.
- **L19 (01/12 09:08, Marcelo, verbatim):** "Estuve revisando la extraccion de ayer y no funciono como esperaba … Puse todos los tribunaales y solamente me exxtrajo coosas de el tribunal de Arica … Los demas no los tomo en cuenta o no se que paso... debemos ver bien eso..   porque no es lo que queremos para el funcionamiento... tambien... si estoo no nos vaya a bloquear en el PJUD ya que siento que no lo hemos construido bien"
  - Evidence: searches #2 and #3 each ran busquedas_ok 1 and busquedas_fallidas 229, with "Page.click: Timeout 30000ms … #btnConConsultaFec" (the detail modal left open covers Buscar). Both still ended `lista`.
  - Search #4 failed with "accesoConsultaCausas is not defined"; it was stopped by hand 01/12 (estado fallida, backup 1796127247888).
  - PJUD footprint on 30/11 from 18:00 to 23:00 was 228–373 requests/h, against the usual ~200.
- **L20 (01/12, Marcelo, verbatim):** "Y APARTE... SI ES NECESARIO RELENTIZAR LA BUSQUEDA... ES DECIR SI SE SELECCIONA ALGO.. QUE DEMORE HASTA 12 HORAS EN TRAER LOS DATOS SI ES NECESARIO PARA NO TENER PROBLEMAS"
  - Context: the station outage of 30/11–01/12 was the 5G link throttled to ~30 KB/s (speed test 29,656 B/s), most likely a data cap.
- **L23 (03/12 18:00, Marcelo):** "desde las 15:00 que sigue pegado en lo mismo y ahora son las 18:00" — search #4 had hit the daily cap of 400 at ~13:00 while the page said "En curso". Chose: let it resume at midnight and fix the notice.
- **L22 (02/12, Marcelo):** "hay que cambiar un poco el excel de descarga por estos: Rut Demandado, Nombre Demandado, Rut Demandante, Nombre Demandante, URL PDF, Monto, Rol, tribunal, fecha". Choices: RUT stored for Excel only, enabled when Carla confirms; PDF link without storing the PDF, test first ("Es que no hay otra manera de no guardar esos PDFs pero si obtener los links? Si es solo para la descarga"); complete old causas slowly.
- **L21 (01/12 17:00, Marcelo):** about search #4, paused by hand until 02/12 11:38, the page said "En curso". Agreed ("Dale") to show it as paused.
- **L4 (screenshots):** `~/segal-diag/capturas/pjud_pub_1.png` (search form: Desde/Hasta, Competencia Civil, Tribunal, Corte Todos) and `pjud_pub_2.png` (results Rol/Fecha/Caratulado/Tribunal with a lupa; a reCAPTCHA badge is visible).
- **L27 (09/12, T28a built; backend only, not deployed):**
  - **Migration 102:** `pjud_demandas_publicas.estado_confirmacion` (`por_confirmar` | `confirmada_sin_abogado` | `con_abogado`, NOT NULL, server default `confirmada_sin_abogado`, so every existing row becomes confirmed) and `pjud_busquedas.prioridad_tribunales` / `prioridad_demandantes` (JSON, nullable).
  - **Markers, one meaning each:** "no disponible" is not a state. A `por_confirmar` row that PJUD no longer returns keeps its state and gets the existing done markers `partes_rut` [] + `pdf_storage_key` "", so the queue never retries it. On a confirmed row, "" still means "PDF unreadable after its one retry".
  - **One queue:** `confirmar_pendientes` replaces the S24.4/S27.4 backfill. Its work is every `por_confirmar` row plus every confirmed row lacking RUTs or a stored PDF. `completar_pendientes`, `hay_pendientes_backfill` and `backfill_con_presupuesto` remain as aliases.
  - **Queue order:** priority matches first, then newest fecha de ingreso, then tribunal. A priority match means the causa is linked to a search that lists its tribunal, or the carátula contains a demandante text. Before opening a causa, its tribunal is searched from the causa's day back to the oldest queued causa of that tribunal within 30 days. That answer is reused for at most 20 min.
  - **Confirmation results:**
    - sin abogado → `confirmada_sin_abogado`, then the PDF is read at once. If unreadable, it stays NULL and the queue retries it once.
    - With a lawyer → `con_abogado`. Litigante names are kept; RUTs and the PDF are not.
  - **Counts:**
    - `encontradas` = linked causas that are not `con_abogado`.
    - `guardadas` = candidates stored by the search, including ones later found `con_abogado`.
    - `nuevas` and `sin_revisar` never count `con_abogado`.
  - **S14.3 re-check:** a confirmed causa reviewed more than 7 days ago goes back to `por_confirmar` when a listing sees it again. If PJUD no longer returns it, it keeps `confirmada_sin_abogado`.
  - **Daily modal cap (S25):** it now stops only the confirmation. The listing opens no modals, so a search is never paused until midnight anymore.
  - **Pace bound:** listing is bound by `PUBLICO_PAUSA_TRIBUNAL_S` (60 s ± 25 %), about 50 searches/hour. A month × 230 tribunals per-tribunal listing takes about 4.5 h, not the 3 h estimated in S28.1. When the single "Todos" search is accepted, the listing costs 1 action.
  - **Excel names of a candidate:** they come from its listing carátula ("DTE/DDO", cut at ~25 chars by PJUD) until it is confirmed. Its RUT columns stay empty.
  - **API:**
    - `estado_confirmacion` is added to list items, detail and export items.
    - list and export accept the filter `estado_confirmacion=todas|confirmadas|por_confirmar`.
    - Detail of a `con_abogado` causa → 404 "Link no válido.".
    - The busqueda object gains `confirmadas`, `por_confirmar`, `con_abogado`, `prioridad_tribunales` and `prioridad_demandantes`.
    - `PATCH /{token}/busquedas/{id}/prioridad`: a field left out is kept, `[]` clears it, 404 "Búsqueda no encontrada.". It is allow-listed for procuradores.
  - **Edge not migrated:** a row stored before S28 whose later re-check found a lawyer (`pjud_causas_revisadas.tiene_abogado` true) stays `confirmada_sin_abogado` in the DB. It is never linked again.
- **L28 (09/12, S28.5 analysis, offline):**
  - **Hypotheses checked against the code:**
    - **Skipped while a lawyer sync runs?** No. The search runs as its own 5-min job on the same event loop. The only tracking gate is `seguimiento_fallando`: the last 3 sync rows of 6 h all `failed`.
    - **`max_instances` dropping runs?** No effect. A fire that lands during a run is skipped, and the next fire follows the end of the run within 5 min.
    - **Browser restarted per run?** Yes, once per run. That costs one page load, not actions.
    - **A run doing a couple of actions and stopping?** Refuted. A fake-clock simulation of the real job with healthy PJUD answers reaches 90 actions/hour.
  - **Reproduced with fakes + fake clock:** a "todos" search answered by ONE single search (S3.3, ~690 C rows), with each detalle token living ~30 min (L7) and a modal + inline PDF taking ~50 s per causa. The one-phase run outlived the answer: after ~30 min every modal waited 60 s and failed. Those failures were too slow to ever reach the hourly budget (~45 failed actions/hour), so the run kept working the dead answer for ~14 h with zero useful actions.
  - **Fix:** S28 removes this structurally. The listing saves candidates and opens no modals. The confirmation searches each tribunal right before its modals and reuses an answer for at most 20 min. One run also continues from the listing into the confirmation in the same browser, re-checking tracking health first.
  - **Not verified:**
    - That this was search #5's actual cause: station logs were not read.
    - How PJUD answers an expired detalle token.
    - A possible additional factor: on 09/12, 11/15 overnight syncs were cut by the 45-min limit (estacion-resiliencia L9), which trips `seguimiento_fallando` and skips the search entirely.
- **L30 (11/12, T29a built; backend only, not deployed):**
  - **Migration 103:** `pjud_demandas_publicas.pdf_solicitado_at` (timestamp, nullable, naive UTC). Existing rows stay NULL.
  - **`pdf_estado`** (`app.models.demanda_publica.pdf_estado`), checked in this order:
    - a stored key → "disponible";
    - `""` → "no_disponible";
    - `pdf_solicitado_at` set → "pedido";
    - otherwise null.
  - **Request endpoint:**
    - It writes `pdf_solicitado_at` only while the key is NULL and no request is pending. The first request keeps its place in the queue.
    - A `""` row is not queued again: the endpoint answers 202 "no_disponible".
    - A `por_confirmar` causa can be requested. The station confirms it and then reads its PDF. If it turns out `con_abogado`, the request is cleared.
  - **Queue:**
    - Requested PDFs come first, ordered by `pdf_solicitado_at` then id. After them comes the S28.3 order.
    - A confirmed row lacking only its PDF is no longer work. A row lacking RUTs is completed by its modal only.
  - **One retry of an unreadable PDF:**
    - It is tracked in the run counters (`pdf_ilegibles`, by demanda id), so no extra column is needed.
    - On the 2nd unreadable read the row is marked `""` and the request is cleared.
    - An upload failure keeps the request and counts as a run failure.
  - **Scheduler unchanged:** requests run inside `confirmar_pendientes`, behind the same tracking-health gate.
    - Like the confirmation, they wait while a search still has listing work.
    - A requested causa whose tribunal is missing from the catalogue stays "pedido", skipped like the confirmation.
- **L24 (04/12 17:17, Marcelo):** "puedes mejorar esto datepicker por los de shadcn" (screenshot of the native date input in Consultar al Poder Judicial). Recorded late; the original insertion anchor did not match.
- **L25 (07/12, Marcelo):** About 205 of 721 rows had no RUT, and the URL PDF did not open. Marcelo: "Me gustaria guardar el PDF en nuestra nube.. pero va a ocupar espacio innecesario". Chose private storage with 90-day automatic deletion, and "Excel completo, unas 18 a 20 horas" over speed. Recorded late.
- **L26 (09/12, Marcelo):** Search #5 (all of January 2026, 230 tribunals) cannot fit the agreed 14–16 h, because it needs about 20k modals. Marcelo: "la idea es poder refactorizar y mejorar esto de la busqueda". Chose to list first (the whole month in about 3 h) and to confirm sin abogado in the background with priorities: "Si dale con esta mejora". Recorded late.
- **L29 (11/12, Marcelo):** Search #5 had 772 confirmed and 4,047 por confirmar. Confirmation costs 2 actions per causa and pauses while tracking is cut. Marcelo chose "Confirmar sin PDF + botón Traer PDF". Recorded late.
- L32 (14/12, Carlos via Marcelo): "si descargo el excel no aparece la url.. y la mitad sin rut demandado ... vamos a tener que hacer un cambio, no sirve así para nada, descargar el PDF y pasarlo por el extractor". Measured Feb-2026: 1,997 confirmada_sin_abogado (100% RUT, 0 PDF, 0 text) and 2,206 por_confirmar (0 RUT; the RUT appears at confirmation). Marcelo chose A: confirm fast first, then an automatic PDF + extractor queue.
- **L33 (14/12, T30 built; backend only, not deployed):**
  - **Migration 104:** `pjud_demandas_publicas.pdf_intentos` (int, NOT NULL, default 0) and `pdf_reintento_at` (timestamp, nullable, naive UTC). Existing rows get 0 / NULL, so every confirmed causa without a PDF enters the queue at once (backfill).
  - **Own entry point, same steps:** `descargar_pdfs_automaticos` reuses the S29 steps: tribunal search reused while fresh, modal (`_abrir_modal`), RUTs when missing and the token (`_completar_confirmada`), PDF read (`_leer_pdf`), then store + extractor (`_guardar_pdf`). `confirmar_pendientes`, `hay_por_confirmar` and the S29 retry rule are unchanged.
  - **Station:** in the same browser session the queue runs after `confirmar_pendientes`, behind the same listing, budget, tracking-health and PJUD-pause gates. The 5-min hook now also starts a run when only automatic work exists (`pdf_automatico_con_presupuesto`).
  - **Gate:** the queue does nothing while a `por_confirmar` candidate or a manual request is still queued (searchable tribunal, not marked). A confirmed row lacking RUTs does not hold it back.
  - **Queue:** `confirmada_sin_abogado`, `pdf_storage_key` NULL, not requested, not marked, with a fecha de ingreso, a catalogue tribunal and no pending backoff. Order: S28.3 priority matches, then newest fecha, then tribunal, then id.
  - **Backoff (S30.4):** a failed search, modal, unreadable PDF, failed upload, or a causa missing from PJUD's answer backs off for 1 h, doubled per consecutive failure (7 days max), with no give-up. Unlike S29.3, a missing causa is not marked `""`, so one odd answer cannot drop a whole tribunal. 3 consecutive PJUD or storage failures stop the run. A stored PDF resets both columns.
  - **pdf_estado unchanged:** an automatic row reads null until stored. "Traer PDF" still moves it to the manual queue.
  - **Changed test:** the S29.1 scheduler test "triggers a run only when requested" now states S30.1: a confirmed row without a PDF triggers a run until stored or marked, except during its backoff.
- L34 (14/12, Carlos via Marcelo): "para hacerlo mas rapido y se entienda, este excel es el que debe entregar . direccion - comuna y materia no" — reference ListadoPdfs_2026-10-02.xlsx (structure measured without personal data: 10 columns; dirección, comuna and materia dropped; RUT demandado split from its DV, RUT demandante joined with its DV; MONTO is digits as text with 0 when unknown; one row per PDF).
- **L35 (14/12, T31 built; backend only, not deployed):**
  - **Export contract:** `GET /{token}/export` now returns `{hoja: "Listado", columnas: [7 headers], items: [...]}`. Each item has exactly the 7 S31.1 headers as keys, in order, and every value is a string. The S16/S24/S28.4/S29.4 item fields are gone from the export: fecha_ingreso, rol, tribunal, caratulado, nueva, texto_demanda, estado_confirmacion and pdf_estado. The list and detail endpoints keep `nueva`, `estado_confirmacion` and `pdf_estado`.
  - **RUT:** dots and spaces are removed, then the value must match `^\d{1,8}-?[\dK]$` (DV uppercased). Anything else gives empty RUT cells and is never guessed. The names come from the litigantes (a `por_confirmar` candidate takes them from its carátula, S28.1). The RUTs come from `partes_rut`, only while the switch is exactly 1.
  - **Helpers:** `demanda_estructura.fila_listado`, `separar_rut`, `HOJA_LISTADO` and `COLUMNAS_LISTADO`. `partes_para_excel` stays, used only by its own service tests.
  - **Changed tests:** the API export tests and `test_pjud_busqueda_rapida::test_export_and_viewer_work_with_rows_without_a_stored_pdf` now assert the S31 keys. The filter and con_abogado assertions are kept; rows are matched by name or by URL, since the export has no ROL column.
  - **Deploy order:** the front (`DescargarExcelBtn.tsx`) must read `hoja`/`columnas`/`items` and must ship before the backend. Today it maps the old keys into the S24 headers and the sheet "Causas", so a backend-first deploy downloads a mostly empty Excel. Its tests pin the old columns: `DemandasPublicas.progreso.test.tsx`, `DemandasPublicas.confirmacion.test.tsx`.
- L37 (15/12, Carlos): "marcelo favor revisar la ultima descarga del pjud, como el loly, que hacemos??" Measured: search #7 (October 2025, created 14/12 21:00) is fully listed but all 4,627 rows are por_confirmar, so the Excel has no RUT, URL or monto. Queue: #5 with 3,862 pending, #6 with 1,862 pending and 2,236 confirmed but 1 PDF, #7 with 4,627 pending; about 10,350 at about 58/h. The S30 PDF queue never starts while anything is pending. Marcelo chose A: one search at a time, complete.
- L38 (Marcelo, 15/12): "si la info la da el PJUD en 1 o 2 minutos.. luego vamos al detalle y extraemos todo.. ... luego de tener toda la info y el detalle nosotros deberiamos filtrar ... Quizas el PDF no traerlo... o traerlo despues.. eso tengo que verlo con gerencia". S32.2 rewritten (confirm every causa of the active search first, PDFs after) and S32.6 added (automatic PDF switch). The pace goes to 180/h in a separate change; `PUBLICO_MAX_ACCIONES_HORA` is not touched here.
- **L39 (15/12, T32 built; backend only, not deployed):**
  - **Migration 107:** `pjud_busquedas.activa_elegida_at` (timestamp, nullable, naive UTC) keeps the explicit choice; the endpoint clears it on every other search, so at most one row has a value. `pjud_demandas_publicas.confirmacion_intentos` (int, NOT NULL, default 0) and `confirmacion_reintento_at` (timestamp, nullable) hold the S32.4 backoff, separate from the PDF pair.
  - **Worker:** `trabajar_busqueda_activa` runs first the manual requests of any search (S29.3 steps), then the active search: phase 1 confirms its candidates (modal only, `_confirmar_una`); phase 2, once none is left and the switch is on, reads the PDFs of its confirmed causas (`_pdf_automatico`: modal, RUTs when missing, PDF, storage, extractor). Then the next active search, in the same run. Phase 2 opens a new modal per causa (the PDF token must be fresh, S27), so a causa costs modal + modal + PDF; the tribunal search is reused for 20 min.
  - **Has work (S32.3):** a `por_confirmar` row not marked "no disponible" and outside its backoff, or (switch on) a confirmed row with `pdf_storage_key` NULL outside its PDF backoff; with a fecha de ingreso and a catalogue tribunal. A requested PDF is S29 work, not the search's. A candidate in backoff does not hold phase 2 back, so a causa that always fails never blocks its search.
  - **Backoff (S32.4):** a failed tribunal search or modal backs the candidate off 1 h, doubled per failure, 7 days max (`_espera_pdf`); a confirmation either way resets it. 3 failures in a row still stop the run; the next run starts with the other causas. The S28 queue (`confirmar_pendientes`) backs off its failed candidates the same way and skips them while in backoff.
  - **Scheduler:** after the listing, if a search has work (`busqueda_activa_con_presupuesto`), behind the tracking-health gate, the run calls the worker; the S28 confirmation and S30 automatic queues then run only when no search has work, so they serve only causas linked to no search. The 5-minute hook also triggers on active-search work. The listing, PJUD pause, hourly ledger and daily cap gates are unchanged.
  - **Switch (S32.6):** `app_settings.KEY_DEMANDAS_PDF_AUTOMATICO` (goals table, int). At 0: phase 2 is skipped, `hay_pdf_automatico` is false, `descargar_pdfs_automaticos` returns `{"apagado": true}` without touching PJUD, and `pendientes` counts only candidates.
  - **API:** `PUT /{token}/busquedas/{id}/activa` (allow-listed for procuradores): 200 with the busqueda object; 404 "Búsqueda no encontrada."; 409 "La búsqueda ya está completa: no le quedan causas por confirmar ni PDF por traer." when the listing is over (estado not pendiente/en_curso) and nothing is pending; bad link 404 "Link no válido.". A search still listing can be chosen. The busqueda object (list, actual, create, prioridad, activa) gains `activa` (true only for the search the station works now; a chosen search whose causas are all in backoff reads false) and `progreso` {`total` every linked causa incl. con_abogado, `confirmadas`, `con_pdf`, `pendientes` (backoff included)}.
  - **Changed tests:** `test_create_returns_201_with_the_busqueda_object` lists the two new keys.
- **L40 (15/12, verifier B1 on PR #524, fixed; backend only, not deployed):** a confirmada_sin_abogado row with `partes_rut == []` and no PDF stalled every search. The has-work SQL counted it (it only checked `pdf_storage_key IS NULL`), the queue skipped it (`_marcada`), and the loop ended the whole run on the empty queue, so the search stayed active forever, the S28/S30 queues waited, and a browser opened every 5 minutes for nothing. `_completar_confirmada` writes that state itself when the Litigantes pane has no parsable rows.
  - **One predicate:** `sin_marca_sql()` is the SQL twin of `not _marcada` (PDF not "" and `partes_rut` not `[]`, NULL-safe; the JSON is compared as text). The has-work filter, the per-search queue and the page's `progreso.pendientes` all use it, so a row the queue skips is never work and never pending, for a candidate as for a confirmed row. With every causa marked or done, a search is finished (PUT /activa → 409).
  - **The loop never ends early:** a search whose queue is empty, or whose phase was already worked in this run (a causa is opened at most once per run, even when its backoff ends mid-run), is dropped for the rest of the run and the next search is worked. Only the daily cap, the hourly budget, 3 failures in a row or a PJUD block end the run.
- L41 (15/12, Marcelo, after talking to management): "Busqueda por fecha (hasta 1 mes maximo) -> Se extrae el ROL - Fecha - Caratulado y Tribunal para agregarlo en un Excel Pero solo de las causas con letra C -> Luego en el detalle nos vamos directo al Texto Demanda y lo descargamos, es decir descargamos todos esos PDFs pero no los subimos, si no que los guardamos y los zipieamos para luego ser subidos a Sysgal en su extractor... pero eso lo haremos una vez". Answers: ZIP through a "Descargar ZIP" button per search (PDFs named ROL_Tribunal plus the Excel); PDFs of ALL C causas; the firm uploads to Sysgal by hand.
- **L42 (15/12, T33a built; backend only, not deployed):**
  - **C only:** `publico_fecha.es_rol_c` (trimmed, uppercase "C-") and its SQL twin `rol_c_sql()` filter the listing, the S28/S30/S32 queues, `encontradas`, the export, the ZIP and `progreso`. Lowercase "c-" is not C.
  - **Export:** `{hoja: "Listado", columnas: [ROL, FECHA, CARATULADO, TRIBUNAL], items}`, every value a string, FECHA dd/mm/yyyy ("" when unknown). Every C causa of the search, con_abogado included (its PDF is in the ZIP); the screen filters still apply. The RUT switch no longer changes the export.
  - **One pass (active search):** modal → abogado result stored → Texto Demanda PDF read at once with that modal's token, for every C causa. A con_abogado causa keeps its PDF but no RUTs, text nor monto (L27). A modal without a `valorEncTxtDmda` form is marked `pdf_storage_key ""` (no backoff, no PJUD action, `resumen.sin_texto_demanda`). Ledger: 1 search + per causa 1 modal + 1 PDF; the PDF after a paid modal never blocks, so a pass is never split. S32.6 switch at 0: modal only. A search is worked at most once per run. The S28/S30 queues for causas linked to no search are unchanged (con_abogado there still gets the L27 markers).
  - **Migration 108:** `pjud_busquedas.zip_estado|zip_generado_at|zip_bytes|zip_pdfs|zip_storage_key` (nullable). Con_abogado rows with `pdf_storage_key ""` get NULL in it and `partes_rut`, so their search reads their PDF; the downgrade marks them again.
  - **ZIP:** `app/services/demandas_zip.py`, FastAPI background task on the API (never the station). PDFs read one at a time into a temp ZIP file (ZIP_STORED), `listado.xlsx` (openpyxl, write-only), uploaded from disk to `demandas-publicas/zips/<id>.zip`. Names `<ROL>_<TRIBUNAL>.pdf` folded to [A-Za-z0-9_-], `_2`, `_3`… when repeated. A PDF missing from storage is skipped; any other failure → `error`. A build "preparando" for more than 2 h can be asked again.
  - **API:** `POST /{token}/busquedas/{id}/zip` → 202 busqueda object (409 while preparing); `GET` same path → 200 `application/zip` attachment, 409 preparing/error, 404 never asked or object gone, each with a Spanish message; both allow-listed. The busqueda object gains `zip_estado`, `zip_generado_at`, `zip_bytes`, `zip_pdfs` (never the key).
  - **Changed tests:** the S31 export tests (`test_demandas_publicas_listado/export/busquedas/rut_pdf/pdf_pedido/pdf_automatico`, `test_pjud_busqueda_rapida`) now assert the S33.2 columns; the S32.2 traces in `test_busqueda_activa` and the scheduler end-to-end test now assert the one-pass trace.
  - **Deploy order:** the front (T33b) must read the 4 columns before the backend ships.
- L44 (16/12): measured in prod. The hourly ledger used 90–170 actions/h until 03:00. After search #8 (Sept 2025) started listing at 02:21, it used only 15–30 actions/h, because `_run_publico_busqueda` runs the listing exclusively (sync_scheduler.py:663/713) with a 60 s pause per tribunal. Search #5 PDFs stalled: about 37 causas/h on average overnight instead of about 60–90. #8 is at 122/230 tribunals.
- **L45 (16/12, T34 built; backend only, not deployed):**
  - **One worker per run:** `TrabajoActivo` holds the S32/S33 active-search state for the whole station run: the hourly ledger, the daily cap, tribunal answers reused for 20 min, the searches already worked, and the place in the current queue. `trabajar_busqueda_activa(trabajo=…)` continues it. Called without `trabajo`, it works as before.
  - **Interleaving (S34.1):** `procesar_busqueda(entre_tribunales=…)` replaces the plain pause between tribunals. The pause (60 s ± 25 %) is spent on the active search, causa by causa (each causa is 1 modal + 1 PDF, and it is never split). The search stops once the pause has elapsed, and whatever time is left is slept. So the listing's next search never comes sooner than with the plain pause. A gap usually works 1–2 causas, so it lasts about 70–85 s. The pause runs outside the tribunal's error handling, so active-search work never counts as a failed tribunal. Manual PDF requests still go first (once per run). A search that gets its first candidates during the listing becomes the active one in a later pause.
  - **Listing cap:** `PUBLICO_LISTADO_MAX_ACCIONES_HORA` (default 40, 0 = no own cap). Listing searches are counted in a separate per-hour ledger key, `listado_por_hora` (`acciones_listado_hora`), inside the total `acciones_por_hora`. The total is checked first. When the listing's share is spent, the search stays `en_curso` with `pausa_hasta` at the next hour and `resumen["tope_listado"]`. The run goes on with the active search. Only `tope_hora` (the total) ends the run.
  - **Unchanged (S34.3):** the tracking-health gate (checked again before each pause's work and before the post-listing work), the PJUD pause and its block propagation, the 03:30–04:30 window, and the 180/h total. The S28/S30 global queues still wait for any listing.
  - **Simulated (fake clock, 90/h budget, defaults otherwise):** with a listing and an active search together, each hour reaches 81–91 actions. Before this change, the hour got about 48 listing searches and little else, which matches L44's prod evidence.
- L46 (16/12 12:54): measured after S34. Total actions went from 25–30/h up to 70–87/h (listing 10–18/h). Search #8 is at 154/230 tribunals. January PDFs are still only about 25–30/h (1,609/4,993). The limits are the 20 s pause before every modal and queue order: the queue is not grouped by tribunal, so the search cache rarely hits (about 3 actions per causa). Marcelo chose: order by tribunal plus a 10 s pause.
- **L47 (16/12, T35 built; backend only, not deployed):**
  - **Order (S35.1):** `_cola_de_busqueda` sorts by S28.3 priority, then the tribunal's catalogue value, then newest `fecha_ingreso` (was priority, then date). A tribunal's causas are consecutive, so `_filas_para` answers them from one search while it is fresh (20 min): 1 search + per causa 1 modal + 1 PDF. When the answer goes stale mid-group, the next causa searches again once (from the oldest queued causa of that tribunal up to its own day) and that answer serves the rest. Manual requests (S29) and the S28/S30 global queues keep their own order.
  - **Pause (S35.2):** `PUBLICO_PAUSA_DETALLE_S` default 10 (was 20), same ±25 % jitter.
  - **Tests:** `tests/services/test_busqueda_activa_s35.py` (order with priorities, 1 search + 5 modals + 5 PDFs per tribunal with a 2-min-per-causa fake clock, stale answer searched again once, 10 s default with jitter; PRESERVE: hourly cap, S34 listing share, S32.4 backoff, manual requests first).
  - **Changed tests:** the default asserts in `test_pjud_busqueda_ritmo::test_defaults` and `test_pjud_busqueda_rapida::test_defaults_no_daily_cap_and_180_actions_per_hour` now expect 10. The scheduler pace simulations keep their explicit 20 s pause (their timings depend on it); one docstring no longer calls it the default.
