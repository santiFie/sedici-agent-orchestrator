# Feature Specification: Plataforma alineada con el contrato de errores

**Feature Branch**: `feature/platform-base`
**Created**: 2026-12-21
**Status**: Draft
**Input**: Spec 015 del roadmap (cierre de la F2). El merge de `develop` (db7d350) trajo al
pipeline el contrato de errores: el HITL genérico `error_review` reemplazó a `dedup_error_review` y
`dspace_target_review`, se agregaron eventos de recuperación por nodo y se eliminó la memoria
episódica. La plataforma tiene que quedar alineada con eso antes del PR de la rama.

**Depende de:** [011 Bandeja HITL](../011-hitl-inbox/spec.md) y
[014 Pipeline configurable por entorno](../014-core-env-decoupling/spec.md).

## Clarifications

### Session 2026-12-21

- Q: ¿Qué pasos de recuperación se registran como evento `recovery` en la bitácora del run? → A: Todos menos `reported` (ya lo muestra el `progress` del nodo); los pasos repetidos de un mismo nodo, como los de cada PDF de `PDFIngest`, se agrupan en un evento por resultado con su cantidad.
- Q: ¿Qué hacemos con las solicitudes pendientes de los tipos viejos (`dedup_error_review`, `dspace_target_review`) de runs pausados antes del merge? → A: La migración las marca `cancelled` y deja su run en `failed`, no retomable, con un evento que explica que el pipeline cambió y hay que relanzar la importación.

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Resolver desde la bandeja la revisión de un error del pipeline (Priority: P1)

Un catalogador lanza una importación. Un nodo del pipeline encuentra un error que un humano puede
resolver: el deduplicador rechazó un CSV, la colección destino no existe, un servicio no responde
después de los reintentos, etc. El run se pausa con una revisión de tipo `error_review` y el
catalogador (o un revisor) la ve en su Bandeja y la resuelve, sin necesitar un administrador.

**Why this priority**: hoy `error_review` no tiene permiso mapeado y queda reservado a quien
administra roles. Con 9 nodos que pueden pedir esta revisión, casi cualquier problema de un run
deja la importación detenida hasta que intervenga un administrador. Es lo que bloquea el criterio
de cierre de la F2 («un run real resuelto desde la bandeja»).

**Independent Test**: con un run pausado en una revisión `error_review` y un usuario con el rol
`catalogador`, la solicitud aparece en su Bandeja y puede elegir «Reintentar» o «Cancelar la
importación del lote»; el run se reanuda o se cancela.

**Acceptance Scenarios**:

1. **Given** un usuario con el permiso de revisión de errores que puede ver el run, **When** el run
   se pausa en una revisión `error_review`, **Then** la solicitud aparece en su Bandeja y puede
   resolverla.
2. **Given** un usuario sin ese permiso (y sin permisos de administración), **When** abre la
   solicitud, **Then** puede verla si puede ver el run, pero no resolverla.
3. **Given** la base de una instalación existente con roles que tenían los permisos viejos de
   revisión de deduplicación o de destino en DSpace, **When** se aplica la migración, **Then** esos
   roles tienen el permiso nuevo y los permisos viejos ya no existen en el catálogo.
5. **Given** un run en `waiting_approval` con una solicitud pendiente de tipo `dedup_error_review` o
   `dspace_target_review`, **When** se aplica la migración, **Then** la solicitud queda `cancelled`,
   el run queda `failed` sin opción de retomar, y su bitácora y su error explican que el pipeline
   cambió y que hay que lanzar la importación de nuevo.
4. **Given** el código del pipeline, **When** se corre el test que recorre todos los tipos de HITL,
   **Then** cada tipo tiene su permiso y el test pasa sin marcarse como fallo esperado.

---

### User Story 2 - Entender en la bitácora del run qué falló y cómo se recuperó (Priority: P2)

Mientras sigue un run, el operador ve en la bitácora, nodo por nodo, qué error dejó un nodo (con
su código, su categoría y un mensaje legible) y cada paso de la recuperación: reintentos
automáticos que lo resolvieron, PDFs que fueron a cuarentena, errores que llegaron a un humano, qué
decidió el operador y si el nodo terminó bien después de reintentar.

**Why this priority**: el pipeline ya registra estos pasos, pero la plataforma los descarta y
muestra el error como un volcado técnico del objeto. Sin esto, el operador no sabe por qué se pausó
un run ni si un reintento funcionó. No bloquea resolver un run (P1), por eso va segundo.

**Independent Test**: con un run en el que un nodo falla, se revisa y se reintenta con éxito, la
bitácora muestra el error con código y categoría, la decisión del operador y la recuperación
posterior, en orden.

**Acceptance Scenarios**:

1. **Given** un nodo que termina con un error abierto, **When** se registra su progreso, **Then** el
   evento muestra el código del catálogo, la categoría y el mensaje del error, no la representación
   interna del objeto.
2. **Given** un nodo que deja uno o más pasos de recuperación, **When** termina, **Then** la
   bitácora tiene un evento de recuperación por cada grupo de pasos (mismo nivel, resultado y
   código), con el nodo, el nivel (automático, operador, fatal o sin resolver), el resultado, la
   cantidad de pasos y, si existen, el código, los intentos y el tiempo de recuperación.
5. **Given** un lote de PDFs en el que 12 fueron a cuarentena y 3 salieron con reintentos, **When**
   termina `PDFIngest`, **Then** la bitácora muestra 2 eventos de recuperación (uno por resultado,
   con su cantidad), no 15.
6. **Given** un nodo que reporta un error abierto, **When** termina, **Then** el error se ve en su
   evento de progreso y no se registra además un evento de recuperación `reported`.
3. **Given** un paso de recuperación que ya se registró en un tramo anterior del run, **When** el
   run se reanuda, **Then** ese paso no vuelve a aparecer en la bitácora.
4. **Given** un nodo que termina bien sin pasar por ninguna recuperación, **When** termina, **Then**
   la bitácora no muestra eventos de recuperación para él.

---

### User Story 3 - Configurar el entorno del pipeline sin variables obsoletas (Priority: P3)

Quien instala la plataforma copia el ejemplo de variables del pipeline y encuentra exactamente las
que lee el pipeline: las obligatorias con un valor de ejemplo, las opcionales comentadas con su
efecto, y ninguna que haya quedado de la memoria episódica eliminada.

**Why this priority**: hoy el ejemplo nombra una memoria que ya no existe, deja en blanco URLs
obligatorias y omite variables de ajuste que el pipeline sí usa. No rompe un run, pero confunde la
instalación y viola el principio IX de la constitución.

**Independent Test**: comparar las variables del ejemplo con las que lee el pipeline: no sobra
ninguna de la memoria episódica, no falta ninguna de las que lee el grafo y las obligatorias tienen
valor.

**Acceptance Scenarios**:

1. **Given** el ejemplo de variables del pipeline, **When** se lo revisa, **Then** no contiene
   `EPISODIC_MEMORY_DIR` ni `HF_TOKEN`, y el compose de la plataforma tampoco define
   `EPISODIC_MEMORY_DIR` ni `HF_HOME`.
2. **Given** el ejemplo, **When** se lo revisa, **Then** contiene `PDF_INGEST_MAX_CONCURRENCY`,
   `CURATION_MAX_CONCURRENCY`, `ENRICHMENT_MAX_CONCURRENCY`, `MINIO_CONNECT_TIMEOUT`,
   `MINIO_READ_TIMEOUT`, `MINIO_MAX_RETRIES` y `SSL_CERT_FILE` como opcionales, con un comentario
   que explica qué pasa si no se definen.
3. **Given** el ejemplo, **When** se lo revisa, **Then** `METADATA_EXTRACTOR_API_URL` y
   `METADATA_EXTRACTOR_MCP_URL` tienen un valor de ejemplo no vacío.
4. **Given** el ejemplo, **When** se lo revisa, **Then** ningún comentario menciona el HITL de
   revisión del destino en DSpace ni sugiere corregir credenciales y reintentar desde un HITL.

---

### Edge Cases

- **Rol editado a mano**: un rol (de sistema o no) que tenía solo uno de los dos permisos viejos
  recibe igual el permiso nuevo; un rol que no tenía ninguno no lo recibe (salvo `admin`, que
  siempre tiene todo el catálogo).
- **Solicitudes históricas**: las solicitudes ya resueltas, canceladas o reemplazadas conservan el
  permiso que pedían cuando se crearon; solo cambian las pendientes.
- **Solicitudes de tipos viejos pendientes**: una solicitud pendiente de tipo `dedup_error_review`
  o `dspace_target_review` (creada antes del merge) no se puede completar, porque su run quedó
  pausado en un nodo que ya no existe; la migración la cancela y cierra su run (FR-003a). Si el run
  tenía otras solicitudes pendientes, también se cancelan.
- **Tipo de HITL nuevo sin mapear**: sigue quedando reservado a administradores, con un aviso en los
  logs (comportamiento de la 011, sin cambios).
- **Volver atrás la migración**: el downgrade restituye los dos permisos viejos con sus
  asignaciones (a los roles que tienen el nuevo) y elimina el nuevo; las solicitudes pendientes que
  pedían el nuevo pasan al permiso de administración, como cualquier tipo sin mapear. Los runs que
  la migración cerró no se reabren.
- **Error abierto sin datos completos**: si el error de un nodo no tiene alguno de sus campos, el
  evento de progreso muestra los que tiene y no falla.
- **Muchos pasos de recuperación en un tramo**: un lote de PDFs con cientos de cuarentenas genera
  un solo evento por resultado (FR-007); igual hay un tope por tramo como red de seguridad
  (FR-009).
- **Paso de recuperación sin código**: un reintento automático absorbido no tiene código; el evento
  lo muestra como «sin código».

## Requirements *(mandatory)*

### Functional Requirements

**Permisos de los HITL (US1)**

- **FR-001**: El catálogo de permisos MUST tener un permiso para resolver las revisiones de errores
  del pipeline (`hitl:error_review`), y el tipo de HITL `error_review` MUST mapearse a él.
- **FR-002**: Los permisos `hitl:dedup_review` y `hitl:dspace_target` MUST retirarse del catálogo y
  de los roles, y los tipos `dedup_error_review` y `dspace_target_review` MUST dejar de estar
  mapeados a ellos.
- **FR-003**: Una migración MUST: crear el permiso nuevo; asignarlo a `admin` y a todo rol que
  tuviera alguno de los dos permisos viejos; y eliminar los permisos viejos. Su downgrade MUST
  revertir los permisos y sus asignaciones.
- **FR-003a**: La misma migración MUST cancelar las solicitudes pendientes de tipo
  `dedup_error_review` o `dspace_target_review` (y las demás pendientes de esos runs) y dejar cada
  run afectado en `failed`, no retomable, con un mensaje de error y un evento en su bitácora que
  expliquen que el pipeline cambió y que hay que lanzar la importación de nuevo. El cierre MUST
  quedar registrado en la auditoría como acción del sistema.
- **FR-004**: Los roles de sistema por defecto (`catalogador`, `revisor`) MUST incluir el permiso
  nuevo en una instalación desde cero.
- **FR-005**: El test que verifica que cada tipo de HITL de `core` tiene permiso MUST pasar sin
  `xfail`, y los tests de la plataforma MUST dejar de usar los tipos y permisos retirados como dato
  de prueba.

**Eventos del run (US2)**

- **FR-006**: El evento de progreso de un nodo con un error abierto MUST incluir el error en forma
  estructurada y legible: código del catálogo, categoría y mensaje. MUST NOT guardar la
  representación interna del objeto ni el `context` completo del error.
- **FR-007**: La plataforma MUST registrar eventos de tipo `recovery` con los pasos de
  recuperación nuevos que deja un nodo al terminar, excepto los de resultado `reported` (el error
  abierto ya lo muestra el evento de progreso, FR-006). Los pasos de un mismo nodo con el mismo
  nivel, resultado y código MUST agruparse en un solo evento con su cantidad. Cada evento lleva:
  nodo, nivel, resultado, cantidad, código (si tiene), intentos (si tiene) y tiempo de
  recuperación (si tiene).
- **FR-008**: Un paso de recuperación MUST registrarse una sola vez por run, aunque el run tenga
  varios tramos o el paso aparezca de nuevo en la salida de un subgrafo.
- **FR-009**: Los eventos de recuperación MUST tener un tope por tramo, como los logs (D12.3); si se
  supera, MUST registrarse un aviso con la cantidad omitida.
- **FR-010**: La bitácora del run en la web MUST mostrar los eventos `recovery` con texto legible
  (nivel y resultado en palabras, no solo sus códigos internos) y el error de los eventos de
  progreso con su código y categoría.
- **FR-011**: La traducción de la salida del grafo a eventos MUST seguir sin guardar el estado del
  grafo en ningún evento (D12.2).

**Entorno del pipeline (US3)**

- **FR-012**: `.env.pipeline.example` MUST NOT contener variables de la memoria episódica eliminada
  (`EPISODIC_MEMORY_DIR`, `HF_TOKEN`). Las demás variables que ya no lee el grafo (`DSPACE_MCP_URL`,
  `MINIO_MCP_URL`, `BOTS_MCP_URL`, usadas solo por `core/graph_plan.py`) se limpian en la 023 junto
  con `config.py`.
- **FR-013**: `.env.pipeline.example` MUST incluir como opcionales comentadas las variables de ajuste
  que lee el pipeline: `PDF_INGEST_MAX_CONCURRENCY`, `CURATION_MAX_CONCURRENCY`,
  `ENRICHMENT_MAX_CONCURRENCY`, `MINIO_CONNECT_TIMEOUT`, `MINIO_READ_TIMEOUT`, `MINIO_MAX_RETRIES` y
  `SSL_CERT_FILE`, cada una con su valor por defecto o el efecto de dejarla vacía.
- **FR-014**: `METADATA_EXTRACTOR_API_URL` (obligatoria) y `METADATA_EXTRACTOR_MCP_URL` MUST tener
  un valor de ejemplo no vacío: `http://localhost:8001` y `http://localhost:8005`, los puertos del
  extractor y de su MCP en `make up`.
- **FR-015**: El compose de la plataforma MUST dejar de definir `EPISODIC_MEMORY_DIR` y `HF_HOME`
  para el worker-pipeline.
- **FR-016**: Ningún comentario de `.env.pipeline.example` MUST referirse a un HITL que ya no existe
  (revisión del destino en DSpace) ni proponer corregir credenciales y reintentar desde un HITL.

**Documentación**

- **FR-017**: `docs/platform/hitl.md`, `auth-rbac.md` e `importaciones.md` MUST describir los tipos
  de HITL y los permisos vigentes y el evento `recovery`; las specs 011 y 014 MUST actualizar su
  sección de Assumptions para reflejar que lo pendiente se resolvió en la 015 (o, para los textos
  del catálogo, que se mantienen por decisión de esta spec).

### Fuera de alcance

- Cambiar los textos del catálogo de errores que mencionan el `.env`: son de errores fatales, no
  tienen revisión y no se muestran en la bandeja ni en el run.
- Métricas del lote en el resultado del run, `error_metrics.json` descargable y vistas o filtros de
  errores entre runs (spec 044).
- Mostrar el resumen del lote fuera de la revisión `approve_import` (spec 045).
- Limpiar las variables sin uso de `core/utils/config.py` y las dependencias de la memoria
  episódica (spec 023).
- Que `read_dspace_credentials` deje de leer el archivo `.env` (spec 020).
- Permisos por nodo o por opción dentro de un HITL (N6, postergada).
- Cambios en `core/`: esta spec no los necesita.

### Key Entities

- **Permiso de HITL**: código del catálogo que habilita a resolver un tipo de revisión. Pasa de
  cuatro (`validate_regex`, `dedup_review`, `dspace_target`, `approve_import`) a tres
  (`validate_regex`, `error_review`, `approve_import`).
- **Solicitud de aprobación** (`approval_request`): guarda el tipo de HITL y el permiso que pide; la
  migración cancela las pendientes de los tipos viejos.
- **Paso de recuperación** (`RecoveryEvent` de `core`): nodo, nivel 0–3, resultado, código opcional,
  intentos, cuándo ocurrió el error y duración; tiene un id único.
- **Evento de run**: se suma el tipo `recovery`; el `progress` cambia la forma de su error.

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: Los tests unitarios pasan sin ningún `xfail` de la plataforma (hoy hay 1).
- **SC-002**: Un run real que se pausa en una revisión de error se resuelve desde la bandeja con un
  usuario `catalogador`, sin intervención de un administrador (criterio de cierre de la F2).
- **SC-003**: En ese run, el 100 % de los pasos de recuperación que registró el pipeline (salvo
  `reported`) quedan contados exactamente una vez en la bitácora del run, y ningún evento de
  progreso muestra un volcado técnico del error.
- **SC-004**: El ejemplo de variables del pipeline tiene 0 variables de la memoria episódica y 0
  obligatorias en blanco, y contiene las 7 variables de ajuste que lee el pipeline.

## Assumptions

- El pipeline (`core`) ya emite los pasos de recuperación en la salida de cada nodo
  (`recovery_events`) y no hace falta tocarlo; la plataforma solo los lee.
- Los nodos de recuperación que corren dentro de subgrafos devuelven al padre el estado entero con
  todos sus pasos; como cada paso tiene un id único, la plataforma puede descartar los repetidos.
- El tope de eventos de recuperación por tramo puede reutilizar el valor del tope de logs (200).
- Las instalaciones existentes son de desarrollo; aun así la migración preserva las asignaciones
  que un administrador haya hecho a mano.
- `METADATA_EXTRACTOR_API_URL` es obligatoria solo para la fuente `pdf_minio`; el valor de ejemplo
  usa el puerto del extractor de `make up` (8001).
- `METADATA_EXTRACTOR_MCP_URL` no la lee el pipeline (solo la declara `config.py` y la nombra un
  test de integración); por decisión del usuario igual lleva valor en el ejemplo (puerto 8005 del
  MCP del extractor). Si sobra, la limpieza de `config.py` de la 023 decide su destino.
- La categoría `unresolved` y los niveles 0–3 de recuperación ya están definidos en `core`; la web
  solo los traduce a texto.
