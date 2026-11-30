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

## Tasks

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
- **L4 (screenshots):** `~/segal-diag/capturas/pjud_pub_1.png` (search form: Desde/Hasta, Competencia Civil, Tribunal, Corte Todos) and `pjud_pub_2.png` (results Rol/Fecha/Caratulado/Tribunal with a lupa; a reCAPTCHA badge is visible).
