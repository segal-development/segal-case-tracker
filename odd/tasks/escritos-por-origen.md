# Escritos por origen y por redactor

Split the "Escritos por tipo" chart (screen Escritos Sysgal) into automatic (Sysgal autoservicio) and redactor (encargo) escritos, and show how many each redactor made. Data comes from Sysgal (in production 22/12, Sysgal PR #575/#576).

## Specs
- **S1** Request (verbatim): "Que en vez que salgan todos esos Escritos por tipo, que se divida en dos y me muestre por tipo si han sido generado de manera automatica en Sysgal y cuales por tipo han sido generados por los redactores y cuanto cada redactor"
- **S2** Sysgal contract (verbatim from Sysgal 22/12): "automático = origen "autoservicio" (escrito rápido: Sysgal lo genera desde una plantilla y lo descarga el abogado, sin redactor). No existe otro origen: en Sysgal solo hay "autoservicio" y "encargo"." / "En "encargo", abogado_id/nombre es el abogado que SOLICITÓ".
- **S3** Sysgal contract in production (verbatim): "/api_sync/escritos: cada fila agrega redactor_id (string GEDOC o null) y redactor_nombre (null en autoservicio). /api_sync/escritos_estadisticas agrega por_tipo_origen y por_redactor (solo encargos, una fila null para los sin redactor, anulados excluidos), y ambos endpoints aceptan origen=autoservicio|encargo (otro valor → 400 "origen debe ser autoservicio o encargo"; con origen también filtran total, por_abogado y por_tipo). Sin origen, todo igual que antes. Orden de por_redactor: total desc."
  Shapes: `por_tipo_origen: [{tipo_id, tipo, origen, total}]`; `por_redactor: [{redactor_id: str|null, redactor_nombre: str|null, total, por_tipo: [{tipo_id, tipo, total}]}]`.
- **S4** Backend: `GET /api/v1/escritos-sysgal/estadisticas` passes through `por_tipo_origen` and `por_redactor` (default `[]` when Sysgal omits them, for backward compatibility); `/listado` rows pass through `redactor_id` and `redactor_nombre` (null when absent). Existing fields unchanged. Optional `origen` query param accepted only as `autoservicio|encargo` (else 422) and forwarded to Sysgal.
- **S5** Front: replace the single "Escritos por tipo" chart with two charts — "Escritos automáticos por tipo" (origen autoservicio) and "Escritos de redactores por tipo" (origen encargo) — built from `por_tipo_origen`; add "Escritos por redactor" (chart or table, one row per redactor with total and its types). The null redactor row is labelled "Sin redactor informado". The list shows the redactor for encargos.

## Tasks
- [ ] **T1** S3-S4 backend pass-through + origen param, TDD — route: worker — commit: 
- [ ] **T2** S5 front charts + table + list column, TDD — route: worker — commit: 

## Log
- L1 (Marcelo 22/12): "Che locura como andas? Me han pedido un cambio en esta pantalla : [captura Escritos por tipo] Que en vez que salgan todos esos Escritos por tipo, que se divida en dos y me muestre por tipo si han sido generado de manera automatica en Sysgal y cuales por tipo han sido generados por los redactores y cuanto cada redactor"
- L2 Marcelo approved building after Sysgal answers ("Si dale"). Sysgal confirmed format and deployed 22/12 15:33Z.
