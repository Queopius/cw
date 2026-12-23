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

Esta tabla identifica puntos de control del Core 0.19.1. «En progreso» significa que el requisito aún no cuenta con toda su evidencia de aceptación; no es una declaración de conformidad ni de aceptación de release. El informe de cierre de C1.5.3 atribuye al baseline `9242cab0cc6f794c5badc680d0dbad8cb6c166b1` una suite local con 1204 aprobadas, 2 skips y 0 fallos. La fecha y salida bruta del run no están preservadas en este checkout; la cifra es una referencia reportada, no una ejecución reproducida aquí. No es evidencia de paquete instalado ni aceptación multiplataforma. Permanecen pendientes la aceptación de instalación/actualización/rollback y la recuperación de CW Desktop con dependencias offline disponibles.

| Requisito | Puntos de control | Evidencia verificable | Estado de esta etapa |
|---|---|---|---|
| Q-SEC / SEC-01 | `cw/core/recovery.py`, `cw/core/integrity.py`, `cw/core/workflow.py` | `tests/test_sessions_and_hooks.py`, `tests/test_plan_import.py`, `tests/test_plan_amendment.py` | En progreso; readiness deriva del plan y las propuestas comprueban cobertura de revisión. |
| Q-SEC / SEC-02 | `cw/checks/verification.py`, `cw/checks/review_evidence.py`, `cw/core/revisions.py`, `cw/checks/cargo_vendor_inventory.py` | `tests/test_execution_preflight.py`, `tests/test_plan_revisions.py`, `tests/test_semantic_review_evidence.py`, `tests/test_execution_changes.py`, `tests/test_cargo_vendor_inventory.py`, `tests/test_governed_content_references.py` | En progreso; no se reutilizan recibos de validación cuya validez dependa de entradas que el recibo v1 no ata. Los paths Cargo anidados son explícitos y deben estar ya en alcance; workspaces y datos no soportados siguen bloqueados. La evidencia suplementaria de cambios es acotada; Git omite archivos ignorados y el flujo de eventos no garantiza observar escrituras de todo subproceso externo. |
| Q-SEC / SEC-03 | `cw/core/audit.py`, `cw/cli/commands/lifecycle.py`, `cw/core/integrity.py` | `tests/test_plan_amendment.py` y auditoría de historial | En progreso; la aprobación guarda la propuesta exacta, enlaza sus revisiones y exige que el origen del actor sea `human_cli`. |
| Q-PERF / PERF-01 | `cw/core/commands.py`, `cw/checks/verification.py` | `tests/test_execution_preflight.py` | En progreso; resolución del ejecutable ocurre antes de snapshots costosos y queda fijada al mismo PATH relativo al directorio del proyecto que usa el ejecutor. |
| Q-PERF / PERF-02 | `cw/cli/commands/execution.py`, `cw/core/recovery.py` | `tests/test_legacy_recovery.py`, `tests/test_sessions_and_hooks.py` | En progreso; readiness puede derivarse de artefactos declarados, y una implementación recuperable no se repite por omitir el marker. |
| Q-PERF / PERF-03 | `cw/execution/events.py`, `cw/execution/runs.py`, `cw/ui/live.py`, readiness recovery receipt | `tests/test_live_execution.py`, `tests/test_legacy_recovery.py` | Parcial; se registran comandos de build/test reconocibles, validación, review, duración de readiness recovery y tiempo total. Planificación, otros recovery paths y espera no están separados todavía; no se atribuye el tiempo residual a Core ni al proveedor. |
| Q-ECO / ECO-01 | `cw/cli/commands/execution.py`, `cw/agents/reviewer.py` | Regresiones de readiness y revisión | En progreso; se evita relanzar la implementación cuando la recuperación de readiness es segura. |
| Q-ECO / ECO-02 | `cw/execution/events.py`, `cw/execution/runs.py`, `cw/ui/live.py` | `tests/test_live_execution.py` | Parcial; se retienen los eventos de tokens informados por el proveedor, la interfaz muestra el último evento sin sumar contadores de semántica desconocida, razonamiento no se suma a salida y coste se muestra no disponible. |
| Q-ECO / ECO-03 | Benchmark de esta etapa y `docs/performance/cw-0.19.0-baseline.md` | Métricas locales de CW Desktop | Pendiente; no hay coste fiable ni consumo por fase aprobada. |
| Q-RES / RES-01 | `cw/core/recovery.py`, `cw/cli/commands/execution.py` | `tests/test_legacy_recovery.py`, `tests/test_sessions_and_hooks.py` | En progreso; recuperación conserva el fallo original y valida trabajo antes de reanudar review. |
| Q-RES / RES-02 | `cw/core/audit.py`, `cw/core/plan_amendment.py`, `cw/core/integrity.py` | `tests/test_plan_amendment.py`, `tests/test_plan_revisions.py`, `tests/test_legacy_workflow_recovery_acceptance.py` | En progreso; el historial puede validar un receipt previo cuando su revisión REVISE fue superseded por una enmienda aditiva ligada a la operación y al único evento de historial correspondiente, y coincide el hash archivado. No reactiva la evidencia. |
| Q-RES / RES-03 | `cw/core/rebaseline_recovery.py`, `cw/core/plan_amendment.py`, `cw/cli/commands/execution.py`, `cw/core/preflight.py` | `tests/test_plan_amendment.py`, `tests/test_legacy_recovery.py`, `tests/test_legacy_workflow_recovery_acceptance.py`, `tests/test_preflight_policy.py` | Parcial. El informe de cierre C1.5.3 para SHA `9242cab0cc6f794c5badc680d0dbad8cb6c166b1` registra 1204 tests aprobados, 2 skips y 0 fallos; el log bruto no está versionado aquí. Las regresiones preflight cubren cambio de plan durante sonda, cambio de estado antes del lock, rechazo de start sin aprobación, UNKNOWN bloqueante y ausencia de efectos de autoridad. La suite contiene pruebas de interrupción, recuperación y concurrencia a nivel de Core, pero no demuestra recuperación del host Desktop ni reinicios de plataforma. Los siete retries históricos siguen INDETERMINATE; C1.6 y aceptación multiplataforma quedan pendientes. |
| Q-RES / RES-04 | Herramientas nativas de Python, pytest, Ruff y MkDocs | `make check`, `make docs-check` | En progreso; el mantenimiento y la aceptación se ejecutan directamente, fuera de CW CLI. |

## 10. Norma de calidad de ingeniería

Esta sección establece los requisitos normativos ENG-01 a ENG-08 para Core,
adapters, contratos, documentación, pruebas y herramientas de aceptación. Se
aplica junto con Q-SEC, Q-PERF, Q-ECO y Q-RES. Una solución puede cumplir un
requisito documentado sin que su cumplimiento esté automatizado o medido; el
estado de implementación se registra en la matriz de trazabilidad de la
sección 13.

### ENG-01 — Clean Code

- Los nombres DEBEN describir el concepto, la autoridad y el efecto relevante
  con terminología coherente con los contratos públicos. Las abreviaturas solo
  se usan cuando sean convencionales y no creen ambigüedad.
- Las funciones, módulos y tipos DEBEN mantener responsabilidades acotadas y
  cohesivas. Las responsabilidades de estado, seguridad, transporte,
  persistencia y presentación no se mezclan solo para reducir el número de
  archivos.
- Los errores y estados relevantes DEBEN ser explícitos, clasificables y
  accionables. No se ocultarán fallos, ni se convertirán resultados
  desconocidos en éxito.
- El código muerto solo se elimina con evidencia de que no forma parte de un
  contrato, ruta de compatibilidad, extensión soportada o recuperación.
- La documentación explica decisiones, límites y comportamientos que no son
  evidentes a partir del contrato; no copia comentarios que repiten literalmente
  el código.
- DRY se aplica a semántica realmente compartida, no a coincidencias
  superficiales. KISS favorece la solución menos compleja que conserva las
  garantías. YAGNI evita abstracciones sin un consumidor o necesidad demostrable.
- El formato consistente ayuda a leer, pero no demuestra corrección,
  mantenibilidad ni calidad semántica. No se fijan umbrales universales de
  longitud, complejidad o duplicación: los límites dependen del baseline,
  perfil, riesgo y evidencia del proyecto.

### ENG-02 — SOLID e integridad arquitectónica

Los cinco principios SOLID SE DEBEN considerar al diseñar o modificar
responsabilidades y límites; no son una orden de convertir todo diseño en
orientado a objetos:

- **Single Responsibility:** cada módulo, unidad o componente tiene una razón
  coherente para cambiar.
- **Open/Closed:** las variaciones previstas se expresan mediante contratos y
  extensiones confiables; no se crean puntos de extensión arbitrarios.
- **Liskov Substitution:** una implementación sustituta conserva el contrato,
  las precondiciones y las garantías observables de su abstracción.
- **Interface Segregation:** consumidores dependen de la superficie mínima que
  necesitan, no de contratos amplios por comodidad.
- **Dependency Inversion:** las políticas de workflow y dominio no dependen
  directamente de proveedores, frameworks ni detalles de plataforma cuando
  una frontera pequeña y estable resuelve la dependencia.

Clean Architecture, arquitectura hexagonal, módulos funcionales u otras
estructuras son opciones, no requisitos universales. Cada cambio DEBE mantener
cohesión, acoplamiento razonable, dirección de dependencias y separación entre
dominio, interfaces, infraestructura y presentación según resulte idiomático
para la tecnología. Añadir una capa, interfaz, clase o patrón requiere una
necesidad verificable.

### ENG-03 — Refactorización controlada

Toda refactorización de alcance material DEBE:

1. indicar la causa, el alcance, el riesgo y el baseline exacto;
2. preservar comportamiento y contratos públicos, o identificar y autorizar
   explícitamente el cambio contractual;
3. separar deuda técnica preexistente de regresiones introducidas por el
   cambio;
4. usar pruebas de caracterización o regresión proporcionales al impacto;
5. comparar antes/después cuando la comparación permita detectar riesgo,
   coste o cambios de comportamiento;
6. registrar resultados, límites conocidos y una estrategia de reversión;
7. solicitar revisión independiente para cambios de arquitectura o límites de
   confianza.

Una excepción documenta la razón, responsable, riesgo y condición de cierre.
No puede debilitar una garantía obligatoria de seguridad, integridad o
autorización. La limpieza oportunista o una reescritura masiva sin baseline y
criterios de aceptación no constituye una refactorización aceptable.

### ENG-04 — Gobernanza independiente de tecnología

Los contratos de workflow, estado, evidencia, autorización y completion DEBEN
seguir siendo independientes de lenguajes, frameworks, proveedores de IA,
sistemas operativos, runtimes, gestores de dependencias y herramientas de
calidad. Core puede estar implementado en una tecnología concreta; esa
implementación no debe filtrarse al significado de los contratos de
gobernanza.

Los detalles de ecosistema se resuelven mediante adapters confiables detrás de
interfaces acotadas. Un adapter no cambia quién tiene autoridad, cómo se
aprueba un plan ni qué evidencia satisface un gate. La portabilidad debe
respaldarse con contratos y pruebas en los entornos declarados; una descripción
de arquitectura no equivale a aceptación de plataforma.

### ENG-05 — Perfiles tecnológicos y de framework

Un futuro perfil será un descriptor declarativo, versionado y verificable que
identifique, para un componente o raíz de proyecto:

- fuentes de detección y su procedencia, como manifests, configuración,
  estructura y selección explícita del operador;
- lenguaje, framework y rangos de versión observados, distinguiendo detección
  de confirmación;
- herramientas de calidad y requisitos clasificados como obligatorios,
  recomendados o no aplicables;
- adapters y parámetros cerrados que pueden comprobar cada requisito;
- identidad/hash del descriptor y condiciones que invalidan sus resultados.

La detección automática propone candidatos; no concede autoridad ni infiere
una arquitectura cuando la evidencia es ambigua. En caso de ambigüedad, CW
DEBE pedir confirmación explícita. Los monorepos y proyectos híbridos pueden
asociar perfiles distintos a componentes con raíces confinadas y relaciones
declaradas; un perfil de raíz no puede ocultar un componente no evaluado.

Los ejemplos son posibilidades arquitectónicas, no capacidades implementadas,
certificadas ni afiliaciones oficiales. Los nombres de frameworks no implican
que el proyecto pertenezca o esté respaldado por otro ecosistema.

| Ecosistema | Ejemplos no exhaustivos | Herramientas de calidad posibles |
| --- | --- | --- |
| PHP | Laravel, Symfony, Slim, Laminas | Pint, PHPStan, Psalm, Deptrac |
| Rust | Loco.rs, Axum, Actix, Rocket, Tauri | Clippy, rustfmt |
| Go | Goravel, Gin, Fiber, Echo, Chi | go vet, Staticcheck |
| Python | Django, FastAPI, Flask | Ruff, mypy |
| JavaScript/TypeScript | React, Next.js, Vue, Angular, NestJS | ESLint, TypeScript |
| Java | Spring, Quarkus | PMD, ArchUnit |
| .NET | ASP.NET Core | Roslyn analyzers |
| Ruby | Rails | RuboCop |
| Kotlin | Ktor, Android | Detekt |
| Swift | SwiftUI, Vapor | SwiftLint |
| Dart | Flutter | Dart Analyze |
| C/C++ | Qt y proyectos nativos | Clang-Tidy |

Esta sección define arquitectura futura; C1.5.4 no introduce motor, formato de
perfil, autodetección adicional ni certificación de herramientas.

### ENG-06 — Aplicación determinista y segura

Los perfiles solo podrán referenciar capacidades cerradas, adapters confiables
y parámetros validados. Declarar un perfil NO autoriza por sí solo comandos,
instalaciones, scripts, red, elevación de privilegios, cambios de entorno ni
excepciones de confinamiento.

La futura integración DEBE respetar `cw.preflight.policy.v1`, `cw.preflight.v1`
y el sobre `cw.output.v1`, sin cambiar silenciosamente su semántica. Un
requisito obligatorio no demostrado queda `UNKNOWN` o bloqueado según el
contrato; nunca es `PASS`. Recomendaciones, requisitos obligatorios y
comprobaciones no aplicables se informan por separado. Resultados obsoletos,
configuración manipulada o herramientas no soportadas fallan cerrados.

### ENG-07 — Responsabilidades a través del workflow

| Actor o límite | Responsabilidad de calidad |
| --- | --- |
| Planner | Identificar evidencia de arquitectura y perfiles; fijar baseline, criterios, riesgos y comprobaciones proporcionales. No autorizar su propia propuesta. |
| Implementer | Respetar alcance y contratos; aplicar ENG-01/02 idiomáticamente; evitar regresiones, cambios innecesarios y pérdida de trabajo válido. |
| Deterministic Validation | Ejecutar, según el perfil y plan autorizado, formato/lint, tipos, análisis estático, pruebas, dependencias y reglas arquitectónicas cerradas. No inferir aceptación desde una sola herramienta. |
| Independent Reviewer | Evaluar corrección semántica, responsabilidades, acoplamiento, cohesión, mantenibilidad y regresiones arquitectónicas pertinentes. Un lint exitoso no demuestra por sí solo SOLID. |
| Core y Completion Contract | Mantener autoridad determinista, vincular evidencia con criterios y revisiones, conservar requisitos blocking y exigir autorización explícita para cambios contractuales. |

Las comprobaciones y responsabilidades se ajustan al alcance aprobado. El
reviewer no obtiene permisos de ejecución ni de modificación por evaluar
calidad arquitectónica.

### ENG-08 — Evidencia, regresión y mejora continua

La evidencia de calidad registra cuando corresponda la identidad/versiones de
herramientas, configuración y perfil, baseline, entradas pertinentes, artefactos,
comandos, resultados reales, limitaciones, regresiones y excepciones
autorizadas. No se atribuye PASS a un archivo que solo afirma éxito. Los
umbrales dependen del perfil, contexto y baseline; una métrica ausente se
declara no disponible.

La evidencia válida se reutiliza solo cuando sus dependencias, identidad,
revisión, entorno y política conservan compatibilidad verificable. No se
repiten suite, build, llamadas de IA o refactorizaciones sin causa de
invalidación o requisito de aceptación. Los casos futuros deben cubrir perfiles
desconocidos, monorepos, herramientas ausentes, configuración alterada,
evidencia obsoleta, regresiones estructurales y excepciones no autorizadas.

## 11. Preservación de trabajo verificable

CW DEBE preservar y recuperar trabajo existente verificable sin exigir
automáticamente una nueva implementación. Esto no significa adoptar código
por su mera presencia ni convertir evidencia histórica en aprobación vigente.

La futura capacidad **Governed Artifact Adoption & Workflow Recovery** deberá
considerar inventario y procedencia de artefactos, identidad y hashes,
compatibilidad con el plan autorizado, validez de evidencia, adopción
explícitamente autorizada, continuidad desde la operación realmente necesaria,
corrección focalizada, preservación histórica y reversibilidad. No podrá
fabricar sesiones, readiness, reviews, autorizaciones ni gates. Las pruebas
deben mostrar tanto adopción legítima como rechazo de artefactos o evidencia
incompatibles.

Esta capacidad es un requisito arquitectónico futuro para aceptar CW CLI
0.19.1; **no está implementada ni aceptada** por su sola inclusión en esta
norma. C1.5.5 deberá analizarla antes de diseñarla o implementarla y reutilizar
los mecanismos existentes de plan amendment, readiness, revisión, receipts,
supersession, rebaseline y recovery, evitando un segundo sistema de
gobernanza.

## 12. Calidad e I+D+i

Aplicar esta norma y corregir defectos conocidos constituye mantenimiento
ordinario. Solo se clasifica como I+D+i una actividad que contenga incertidumbre
técnica real, alternativas no resueltas y evidencia experimental que pueda
confirmar o refutar una hipótesis. Una tecnología nueva, un perfil listado o
una tarea de documentación no bastan por sí solos.

Cada investigación registra hipótesis, baseline, método, resultados positivos
y negativos, decisión, limitaciones y relación con Q/ENG. Por ejemplo, el
cierre offline de npm permanece una limitación tecnológica no resuelta; no se
presenta como capacidad probada. Un perfil futuro debe usar las mismas
distinciones entre hecho implementado, experimento, incertidumbre y roadmap.

## 13. Matriz de trazabilidad ENG-01 a ENG-08

El estado describe la **cobertura ejecutable y evidencia del Core en el
baseline**, no el hecho de que esta política se haya escrito. Una norma
documentada no prueba implementación.

| Requisito | Norma canónica y evidencia actual | Cobertura | Carencia / desarrollo futuro | Pilares relacionados |
| --- | --- | --- | --- | --- |
| ENG-01 Clean Code | Esta política; `CONTRIBUTING.md`; límites de módulos en `docs/architecture.md`. | DOCUMENTED_ONLY | No hay un control que mida calidad semántica; no imponer métricas universales. | Q-SEC, Q-PERF, Q-ECO, Q-RES |
| ENG-02 SOLID e integridad | `docs/architecture.md`, `docs/adr/0001-multi-adapter-engine.md`, `cw/application.py` y `cw/adapters/`. Hay separación e inyección en áreas concretas. | PARTIAL | Los cinco principios no se comprueban de forma sistemática; evaluar contratos arquitectónicos por perfil. | Q-SEC, Q-PERF, Q-ECO, Q-RES |
| ENG-03 Refactorización | Esta política y `CONTRIBUTING.md`. | DOCUMENTED_ONLY | No existe un procedimiento automático común ni evidencia antes/después para toda refactorización. Aplicar caso por caso. | Q-SEC, Q-PERF, Q-ECO, Q-RES |
| ENG-04 Independencia tecnológica | `docs/architecture.md`, `docs/adr/0001-multi-adapter-engine.md`, `cw/application.py` y `cw/adapters/`; Core conserva control de workflow. | PARTIAL | El producto tiene implementación Python y dependencias de Codex en flujos actuales; la aceptación de plataforma no es universal. | Q-SEC, Q-PERF, Q-ECO, Q-RES |
| ENG-05 Perfiles tecnológicos | `docs/planning.md` detecta stacks como pistas; no afirma arquitectura. | NOT_IMPLEMENTED | No existe formato/versionado de perfil ni selección por componente, monorepo o framework. Requiere análisis posterior. | Q-SEC, Q-PERF, Q-ECO, Q-RES |
| ENG-06 Aplicación segura | `docs/preflight.md`, `cw/core/preflight.py`, `cw/preflight/adapters/executable.py`, schemas `cw/schemas/preflight-policy-v1.schema.json`, `cw/schemas/preflight-v1.schema.json` y `cw/schemas/output-v1.schema.json`. | PARTIAL | Solo están implementadas sondas de ejecutables; no hay perfiles, cierre offline npm ni catálogo general de adaptadores. | Q-SEC, Q-PERF, Q-ECO, Q-RES |
| ENG-07 Responsabilidades de workflow | `docs/planning.md`, `docs/gates-and-reviews.md`, `docs/completion-contracts.md` y la separación Core/reviewer/validator descrita en `docs/architecture.md`. | PARTIAL | Falta una evaluación arquitectónica repetible vinculada a perfiles y criterios específicos de proyecto. | Q-SEC, Q-PERF, Q-ECO, Q-RES |
| ENG-08 Evidencia y regresión | Q-SEC/Q-PERF/Q-ECO/Q-RES, receipts, hashes, gates y checks `make check`/`make docs-check`. | PARTIAL | No se registran perfiles tecnológicos generales ni baselines/umbrales de todas las herramientas; la recuperación Desktop no está aceptada. | Q-SEC, Q-PERF, Q-ECO, Q-RES |

La cobertura puede cambiar solo con implementación o evidencia identificable;
no se eleva por actualizar esta tabla.

## 14. Límites pendientes de aceptación

La norma de ingeniería no cierra por sí sola la aceptación de Core 0.19.1. En
esta etapa siguen pendientes o fuera de verificación:

- El cierre completo de dependencias offline (`dependency.offline_closure`),
  que no está implementado ni demostrado.
- La identidad criptográfica y la inmutabilidad del ejecutable, que no se
  establecen mediante esta etapa documental.
- La aceptación multiplataforma del candidato.
- El aislamiento efectivo de los entornos de ejecución.
- La reconciliación de los siete retries históricos de CW Desktop; todos
  permanecen `INDETERMINATE` y no se reconstruyen identidades ni cierres.
- Las observaciones preexistentes de Ruff, que quedan fuera de alcance y no
  fueron reanalizadas ni corregidas en C1.5.4.

Estos límites no se convierten en PASS por aparecer en documentación. Deben
resolverse o aceptarse explícitamente en la etapa de aceptación correspondiente.
