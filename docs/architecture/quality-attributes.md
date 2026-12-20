# CW CLI Core — Directiva permanente de ingeniería y calidad

v1.0 | 19 de diciembre de 2026 | Política normativa permanente de CW CLI Core

## 1. Propósito y principio rector

Maximum assurance. Minimum overhead. — Máximas garantías. Mínima sobrecarga.

CW debe aumentar la calidad y productividad de la ingeniería asistida por IA, con seguridad, rendimiento, eficiencia económica y resiliencia como atributos permanentes y medibles. Esta directiva es independiente de la versión y se aplica a Core, sus contratos públicos, adaptadores y futuras interfaces. No constituye una afirmación de capacidades ya verificadas.

## 2. Requisitos normativos

### Q-SEC — Seguridad

SEC-01. Core DEBE conservar la autoridad determinista sobre estados, gates, evidencias, autorizaciones y Completion Contract. La IA aporta resultados, no decisiones autoritativas.

SEC-02. Toda evidencia DEBE vincularse a entradas, identidad, revisión y entorno pertinentes; los cambios incompatibles invalidan su reutilización.

SEC-03. Las operaciones sensibles DEBEN respetar alcance, mínimo privilegio, aprobación humana cuando corresponda y trazabilidad. Ante evidencia inválida o desconocida, bloquear de forma explícita.

Aceptación: pruebas positivas y negativas de autorización, integridad, concurrencia y evidencia obsoleta. Cero aprobaciones inválidas observadas en la suite definida.

### Q-PERF — Rendimiento

PERF-01. Detectar incompatibilidades estructurales y contractuales tan pronto como sea viable, antes de operaciones costosas.

PERF-02. Evitar repeticiones sin causa técnica; reutilizar resultados únicamente si su validez es demostrable mediante entradas, dependencias, entorno y política.

PERF-03. Registrar duración por planificación, implementación, compilación, validación, revisión, recuperación y espera. Diferenciar tiempo de Core y proveedores externos cuando sea medible.

Aceptación: benchmark comparable, recuento de operaciones repetidas y explicación de regresiones. No imponer un tiempo universal por fase.

### Q-ECO — Eficiencia económica

ECO-01. Minimizar contexto redundante, llamadas de inferencia y sesiones innecesarias sin omitir instrucciones ni evidencia relevante.

ECO-02. Registrar tokens de entrada, salida y caché cuando el proveedor los exponga; distinguir valores medidos, estimados y no disponibles. No inferir costes reales de una suscripción a partir de tarifas API.

ECO-03. Medir coste por fase aprobada y entrega verificada cuando exista información fiable, incluyendo intentos fallidos. Los presupuestos y límites deben ser explícitos; alcanzarlos no autoriza saltarse controles.

Aceptación: comparación de consumo para tareas equivalentes, con misma calidad de salida y criterios de aceptación.

### Q-RES — Resiliencia

RES-01. Todo bloqueo conocido debe tener una salida oficial segura o una explicación explícita de la intervención necesaria. No fabricar transiciones ni evidencia.

RES-02. Preservar trabajo válido, historial y evidencias compatibles; respaldar metadatos antes de recuperaciones destructivas y exigir CAS y autorización cuando proceda.

RES-03. Probar interrupciones, reinicios, concurrencia, errores de infraestructura y enmiendas. La recuperación debe ser idempotente cuando el contrato lo permita y no aprobar gates prematuramente.

RES-04. Core debe poder diagnosticarse, repararse y probarse mediante herramientas externas sin depender de su propia orquestación.

Aceptación: recuperación reproducible, tiempo de recuperación, proporción de trabajo preservado y ausencia de bloqueos sin salida en escenarios cubiertos.

## 3. Protocolo permanente de medición

Comparar A: Codex directo; B: Codex gobernado por CW. Utilizar tareas, commits iniciales, modelos, configuración, herramientas, recursos, criterios de aceptación y condiciones de caché equivalentes. Separar ejecuciones frías y calientes; repetir cuando sea viable y registrar variabilidad, fallos y limitaciones. Evaluar la calidad final con el mismo conjunto independiente de pruebas. No excluir intentos fallidos ni comparar tareas incompletas como entregas equivalentes.

Indicadores: tiempo total y por actividad; mediana y percentiles cuando haya muestras suficientes; operaciones redundantes; tokens por entrega; coste verificable por entrega; tasa de aceptación; violaciones de integridad; tiempo de recuperación y trabajo preservado. Una métrica ausente se declara no disponible, nunca cero.

Los umbrales cuantitativos se fijarán tras establecer la baseline y serán versionados. No se declaran porcentajes de mejora sin medición.

## 4. Política de decisiones y releases

Ninguna optimización puede reducir las garantías obligatorias de seguridad o integridad. Las compensaciones entre atributos deben documentarse mediante una decisión técnica con alternativas, impacto, evidencia y autorización cuando proceda.

Cada cambio relevante debe identificar los requisitos Q afectados, pruebas asociadas, impacto en métricas y compatibilidad. Cada release debe presentar resultados comparables, regresiones, limitaciones y riesgos residuales. Una regresión material exige corrección o aceptación explícita y documentada; una violación de seguridad obligatoria bloquea la entrega.

## 5. Incorporación al repositorio

Ruta normativa: `docs/architecture/quality-attributes.md`, enlazada desde `AGENTS.md`, README, arquitectura, contribución y release process. Esta estructura se verificó contra el repositorio.

Vincular identificadores SEC, PERF, ECO y RES a pruebas de regresión, benchmarks, criterios de revisión y checklist de release. El estado actual y sus límites se documentan en `docs/performance/cw-0.19.0-baseline.md`. Incorporar observabilidad local y minimizada, sin enviar datos sensibles ni activar telemetría remota sin autorización. Mantener contratos de salida compatibles o versionar cambios incompatibles.

No convertir esta política en una nueva capa de orquestación costosa: automatizar comprobaciones deterministas y aplicar pruebas proporcionales al impacto.

## 6. Aplicación inicial: 0.19.1

El incidente de CW Desktop en 0.19.0 constituye el primer caso de aceptación: readiness inválido detectado tarde y recuperación bloqueada. Reproducir el defecto, verificar detección temprana, enmienda auditable y recuperación sobre una copia aislada, conservando código, cuatro fases y once requisitos blocking. Medir rendimiento y consumo disponibles sin atribuir automáticamente toda la duración a Core.

La reparación de Core se realiza directamente con Codex y herramientas externas; CW solo se usa como objeto de prueba. No reiniciar ni duplicar el trabajo en curso. No ampliar autorizaciones, modificar la instalación global ni publicar código por efecto de esta directiva.

## 7. Mandato de incorporación para Codex

Incorpora esta directiva como política permanente de calidad de CW CLI Core. Identifica los contratos, módulos, pruebas y documentación afectados; establece trazabilidad entre requisitos y evidencias. Integra los cambios compatibles con el alcance autorizado de 0.19.1 y propone por separado las mejoras mayores. Conserva seguridad, rendimiento, eficiencia económica y resiliencia como criterios de diseño y aceptación en futuras versiones. No reinicies el trabajo actual ni utilices CW para orquestar su propia reparación. Presenta las rutas definitivas, cambios, métricas disponibles, pruebas y limitaciones antes de solicitar aprobación de release.

## 8. Posicionamiento comercial

Seguridad: reducción del riesgo. Rendimiento: aumento de productividad. Eficiencia económica: reducción del coste operativo. Resiliencia: continuidad del desarrollo. CW debe demostrar estas ventajas con benchmarks reproducibles y evidencias auditables, no con promesas sin verificar.

Estado: incorporada como política normativa de Core el 19 de diciembre de 2026. La conformidad de cada requisito debe demostrarse con las pruebas y evidencias indicadas; la incorporación documental no implica que Core ya cumpla todos los requisitos. Fuente: decisión estratégica y diagnóstico de CW Desktop discutidos el 19 de diciembre de 2026.

## 9. Trazabilidad de implementación y evidencia

Esta tabla identifica puntos de control del Core 0.19.1. «En progreso» significa que el requisito aún no cuenta con toda su evidencia de aceptación; no es una declaración de conformidad ni de aceptación de release. La suite local completa del candidato obtuvo 1.125 aprobadas, 2 skips y 3 warnings. Permanecen pendientes el artefacto instalado, actualización/rollback, la revisión independiente final y la recuperación de CW Desktop con sus dependencias offline disponibles.

| Requisito | Puntos de control | Evidencia verificable | Estado de esta etapa |
|---|---|---|---|
| Q-SEC / SEC-01 | `cw/core/recovery.py`, `cw/core/integrity.py`, `cw/core/workflow.py` | `tests/test_sessions_and_hooks.py`, `tests/test_plan_import.py`, `tests/test_plan_amendment.py` | En progreso; readiness deriva del plan y las propuestas comprueban cobertura de revisión. |
| Q-SEC / SEC-02 | `cw/checks/verification.py`, `cw/checks/review_evidence.py`, `cw/core/revisions.py` | `tests/test_execution_preflight.py`, `tests/test_plan_revisions.py`, `tests/test_semantic_review_evidence.py`, `tests/test_execution_changes.py` | En progreso; no se reutilizan recibos de validación cuya validez dependa de entradas que el recibo v1 no ata. La evidencia suplementaria de cambios es acotada; Git omite archivos ignorados y el flujo de eventos no garantiza observar escrituras de todo subproceso externo. |
| Q-SEC / SEC-03 | `cw/core/audit.py`, `cw/cli/commands/lifecycle.py`, `cw/core/integrity.py` | `tests/test_plan_amendment.py` y auditoría de historial | En progreso; la aprobación guarda la propuesta exacta, enlaza sus revisiones y exige que el origen del actor sea `human_cli`. |
| Q-PERF / PERF-01 | `cw/core/commands.py`, `cw/checks/verification.py` | `tests/test_execution_preflight.py` | En progreso; resolución del ejecutable ocurre antes de snapshots costosos y queda fijada al mismo PATH relativo al directorio del proyecto que usa el ejecutor. |
| Q-PERF / PERF-02 | `cw/cli/commands/execution.py`, `cw/core/recovery.py` | `tests/test_legacy_recovery.py`, `tests/test_sessions_and_hooks.py` | En progreso; readiness puede derivarse de artefactos declarados, y una implementación recuperable no se repite por omitir el marker. |
| Q-PERF / PERF-03 | `cw/execution/events.py`, `cw/execution/runs.py`, `cw/ui/live.py`, readiness recovery receipt | `tests/test_live_execution.py`, `tests/test_legacy_recovery.py` | Parcial; se registran comandos de build/test reconocibles, validación, review, duración de readiness recovery y tiempo total. Planificación, otros recovery paths y espera no están separados todavía; no se atribuye el tiempo residual a Core ni al proveedor. |
| Q-ECO / ECO-01 | `cw/cli/commands/execution.py`, `cw/agents/reviewer.py` | Regresiones de readiness y revisión | En progreso; se evita relanzar la implementación cuando la recuperación de readiness es segura. |
| Q-ECO / ECO-02 | `cw/execution/events.py`, `cw/execution/runs.py`, `cw/ui/live.py` | `tests/test_live_execution.py` | Parcial; se retienen los eventos de tokens informados por el proveedor, la interfaz muestra el último evento sin sumar contadores de semántica desconocida, razonamiento no se suma a salida y coste se muestra no disponible. |
| Q-ECO / ECO-03 | Benchmark de esta etapa y `docs/performance/cw-0.19.0-baseline.md` | Métricas locales de CW Desktop | Pendiente; no hay coste fiable ni consumo por fase aprobada. |
| Q-RES / RES-01 | `cw/core/recovery.py`, `cw/cli/commands/execution.py` | `tests/test_legacy_recovery.py`, `tests/test_sessions_and_hooks.py` | En progreso; recuperación conserva el fallo original y valida trabajo antes de reanudar review. |
| Q-RES / RES-02 | `cw/core/audit.py`, `cw/core/plan_amendment.py`, `cw/core/integrity.py` | `tests/test_plan_amendment.py`, `tests/test_plan_revisions.py`, `tests/test_legacy_workflow_recovery_acceptance.py` | En progreso; el historial puede validar un receipt previo cuando su revisión REVISE fue superseded por una enmienda aditiva ligada a la operación y al único evento de historial correspondiente, y coincide el hash archivado. No reactiva la evidencia. |
| Q-RES / RES-03 | `cw/core/rebaseline_recovery.py`, `cw/core/plan_amendment.py`, `cw/cli/commands/execution.py`, `cw/core/preflight.py` | `tests/test_plan_amendment.py`, `tests/test_legacy_recovery.py`, `tests/test_legacy_workflow_recovery_acceptance.py`, `tests/test_preflight_policy.py` | Parcial. `make check docs-check` aprobó la suite local completa: 1204 tests, 2 skips; las regresiones preflight cubren cambio de plan durante sonda, cambio de estado antes del lock, rechazo de start sin aprobación, UNKNOWN bloqueante y ausencia de efectos de autoridad. La suite contiene pruebas de interrupción, recuperación y concurrencia a nivel de Core, pero no demuestra recuperación del host Desktop ni reinicios de plataforma. Los siete retries históricos siguen INDETERMINATE; C1.6 y aceptación multiplataforma quedan pendientes. |
| Q-RES / RES-04 | Herramientas nativas de Python, pytest, Ruff y MkDocs | `make check`, `make docs-check` | En progreso; el mantenimiento y la aceptación se ejecutan directamente, fuera de CW CLI. |
