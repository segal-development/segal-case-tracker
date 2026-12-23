# Prioridad 1 — cifras y alertas del Case Tracker

The firm's list (23/12): "Mientras estas cifras no calcen, el equipo no puede confiar en el semáforo." Five findings; diagnosis by explorer 23/12 (see Log L2). Backend repo + front repo (copy of this file in segal-deudores-web/odd/tasks/).

## Specs
- **S1** (1.1, verbatim) "El semáforo muestra 18 plazos "sin presentar" y la tarjeta "Plazos fatales vencidos sin escrito" muestra 14. Ninguno de los 18 está en la tarjeta. Sí están C-2933-2026, C-13819-2026, C-12193-2026 y C-14024-2026, que el semáforo da como presentados fuera de plazo." → "Una sola regla y una sola lista de vencidos para inicio, Plazos, Agenda y Novedades." Acceptance: "Las cuatro pantallas muestran las mismas causas, con el mismo estado."
  - Decision (Marcelo 23/12): a vencido = plazo fatal vencido SIN escrito ("sin presentar"), within the last 60 days. "Fuera de plazo" (filed late) is shown apart as history, never as pending.
- **S2** (1.2, verbatim) "El gráfico "Antigüedad de vencidos" suma 17 de 22. Llega a 20 días y omite los 5 más antiguos." → "Agregar el tramo "más de 20"." Acceptance: "La suma de las barras es igual al total de vencidos."
- **S3** (1.3, verbatim) "Hay tres totales de causas activas: 14.057 en inicio, 13.775 en Causas y 13.354 en Avance. M2 figura con 6.152 en Cartera y 2.396 en Avance. Avance muestra 38.379 causas morosas, más que las activas." → "Una definición oficial de causa activa y de matriz, usada en todas las pantallas." Acceptance: "El total y cada matriz coinciden a la misma hora de corte. Si una cifra mide otra cosa, su nombre lo dice."
  - Decision (Marcelo 23/12): the official number is the Case Tracker's (es_activa + Case.matriz), same rule and same cutoff on Inicio, Causas and Cartera; Avance keeps Sysgal's figures labelled "según Sysgal".
- **S4** (1.4, verbatim) ""82% al día" se calcula sobre 3.255 causas. Otras 10.802 no tienen seguimiento de plazos." → "Mostrar la base del porcentaje y, al mismo nivel, las causas sin seguimiento con su motivo." Acceptance: "Cada causa sin seguimiento tiene un motivo y se puede filtrar por él."
  - Decision (Marcelo 23/12): reasons sin datos del PJUD aún · terminada · sin plazo activo · patrocinio pendiente · indeterminada; each filterable; the % shows its base.
- **S5** (1.5, verbatim) "C-12350-2026 aparece roja en el inicio, porque vence hoy, y amarilla en Causas, por patrocinio pendiente." → "El plazo fatal manda sobre cualquier otro estado. El patrocinio va como etiqueta aparte." Acceptance: "Una causa tiene el mismo color en todas las pantallas."
  - Decision (Marcelo 23/12): the plazo fatal always wins; patrocinio pendiente and manual liberación are tags that never change the color.

## Tasks
- [x] **T1** S2 aging chart: "más de 20" bucket + unclassified, bars sum to vencidos total (front) — route: worker — commit: front #258 b3742b2
- [ ] **T2** S5 one color source: backend color wins (calendar returns case semaforo; override cannot hide a fatal due today/overdue), front drops computeSemaforo/computeEstado, patrocinio pill neutral — route: worker — commit:
- [ ] **T3** S1 one vencidos service (backend) used by semáforo, tarjeta, Plazos, Agenda, Novedades; reconcile 18 vs 14 by deadline_id first — route: worker — commit:
- [ ] **T4** S4 seguimiento_motivo + base of the % + filter — route: worker — commit:
- [ ] **T5** S3 one activas scope + same cutoff + "según Sysgal" labels — route: worker — commit:

## Log
- L1 (Marcelo 23/12): "Necesito que veamos esto que me enviaron : [captura Prioridad 1: cifras y alertas del Case Tracker, puntos 1.1–1.5]"
- L2 (explorer 23/12): 1.1 four "vencido" rules (verdict vs status vs next_deadline_at vs alerts; windows 30 vs 60; tarjeta skips _is_ours/collapse) — semaforo_alerts.expired_unfiled_deadlines vs cases.py:1055 inline query. 1.2 front RANGES stop at 20 and unclassified not summed (semaforoPlazosAging.ts). 1.3 Inicio (/stats/firm, civil+es_activa, no year floor) vs Causas (/cases/summary with DETAIL_MIN_YEAR floor) vs Cartera (snapshot) vs Avance (Sysgal as received). 1.4 `otros` mixes NULL/gris; no stored reason. 1.5 front computeSemaforo in adapters.ts (calendar) vs backend Case.semaforo; patrocinio pill is amarillo.
- L3 (Marcelo 23/12, answers): vencidos = solo sin presentar, 60 días; activa oficial = Tracker, Avance "según Sysgal"; plazo fatal manda; motivos de sin seguimiento sí (lista recomendada).
- L4 (23/12, prod data, C-12350-2026 = case 28460): semaforo='amarillo', semaforo_motivo=None, semaforo_override=None, patrocinio_pendiente=True, next_deadline_at=2026-12-24, es_activa=True. So the backend color is amarillo with a plazo due next business day; Inicio shows red from the front's own computeSemaforo on calendar dates. Find why the engine says amarillo (threshold ≤1 business day? stale recompute? the "vence hoy" plazo is a different deadline than next_deadline_at?).
