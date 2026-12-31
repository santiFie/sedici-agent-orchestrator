# Feature Specification: Importación y validación en DSpace

**Feature Branch**: `feature/f3-020-dspace-import`
**Created**: 2026-12-31
**Status**: Propuesta
**Input**: Roadmap, F3, spec 020. Cliente DSpace en `packages/clients` con las reglas de
idempotencia de la importación adentro (marcador, «falló» vs. «resultado desconocido», mapfile).
Corta la dependencia hacia `mcps.dspace_mcp`: el MCP pasa a consumir el cliente. Evaluar partir
`ImportToDspace` en lanzar y esperar (N4-B).

## Contexto

La importación definitiva es la única acción del pipeline que no se puede deshacer. Hoy las reglas
que la protegen están repartidas y dependen de piezas que no les corresponden:

- El pipeline usa el cliente HTTP y funciones privadas del servidor MCP de DSpace
  (`mcps/dspace_mcp`). La dependencia está al revés: el MCP es un adaptador.
- La marca que evita importar dos veces, la distinción entre «falló» y «no se sabe cómo terminó» y
  el guardado del mapfile están en el nodo `ImportToDspace`. Otro adaptador, como el agente de la
  F4, no puede reutilizarlas.
- El significado de los errores HTTP de DSpace lo interpreta el grafo, a diferencia de los
  servicios que ya migraron en la 018.

Además, el código actual tiene cuatro defectos en la importación definitiva:

- **Corte de red durante la espera:** un solo error de conexión al consultar el proceso abandona la
  espera. El error dice que se perdió la respuesta «al lanzar» y no incluye el id del proceso,
  aunque ya se conocía.
- **Corte de red al bajar el mapfile:** si DSpace ya informó que la importación terminó bien, un
  error de conexión al pedir los archivos la reporta como resultado desconocido.
- **Credenciales rechazadas al lanzar:** si la sesión vence y DSpace rechaza el nuevo login, el
  error no se traduce. El run falla con una excepción y la marca queda puesta, aunque no se
  importó nada.
- **Respuesta ilegible al lanzar:** si DSpace acepta el pedido pero su respuesta no se puede
  interpretar, el error tampoco se traduce, y el operador no recibe el aviso de verificar en DSpace.

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Un lote nunca se importa dos veces (Priority: P1)

El operador aprueba la importación y el lote se envía a DSpace una sola vez, aunque el proceso que
lo ejecuta se caiga, se corte la red o el paso vuelva a correr.

**Why this priority**: una importación repetida crea ítems duplicados en el repositorio
institucional, y borrarlos es un trabajo manual.

**Independent Test**: con un DSpace simulado, se interrumpe la importación en cada momento posible
(antes de enviar, al enviar, durante la espera, al bajar el mapfile), se vuelve a correr y se cuenta
cuántas importaciones definitivas recibió DSpace.

**Acceptance Scenarios**:

1. **Given** un lote ya enviado a DSpace, **When** el paso vuelve a correr con el mismo lote,
   **Then** DSpace no recibe otra importación.
2. **Given** un lote cuyo envío DSpace rechazó sin procesarlo, **When** se corrige la causa y se
   vuelve a importar, **Then** el lote se envía.
3. **Given** un lote ya importado, **When** se importa otro lote u otra colección en el mismo
   workspace, **Then** el segundo se envía normalmente.
4. **Given** que no se puede dejar registro del envío, **When** se intenta importar, **Then** no se
   envía nada y el error lo explica.
5. **Given** un worker que muere mientras espera una importación con id de proceso conocido, **When**
   el operador elige «Retomar», **Then** el run espera ese mismo proceso e informa su resultado, sin
   enviar el lote de nuevo.
6. **Given** un worker que muere después de enviar y antes de guardar el id del proceso, **When** el
   operador elige «Retomar», **Then** el resultado es `IMPORT_OUTCOME_UNKNOWN`, sin enviar el lote de
   nuevo.

---

### User Story 2 - El operador sabe si falló o si tiene que verificar en DSpace (Priority: P1)

Cuando la importación no termina bien, el run distingue «falló» de «no se sabe cómo terminó». En el
segundo caso muestra el id del proceso, si se conoce, para buscarlo en DSpace.

**Why this priority**: tratar un resultado desconocido como un fallo lleva a reintentar, y
reintentar duplica ítems.

**Independent Test**: una tabla de escenarios (momento de la falla × respuesta de DSpace) con el
code esperado, contra un DSpace simulado.

**Acceptance Scenarios**:

1. **Given** una importación aprobada, **When** falla el login o DSpace rechaza el envío, **Then**
   el resultado es `IMPORT_FAILED`.
2. **Given** una importación enviada, **When** se pierde la respuesta del envío o llega ilegible,
   **Then** el resultado es `IMPORT_OUTCOME_UNKNOWN`.
3. **Given** un proceso en curso en DSpace, **When** se corta la red unos segundos y vuelve dentro
   del plazo de espera, **Then** la espera continúa y el run informa el resultado real.
4. **Given** un proceso en curso, **When** vence el plazo de espera, **Then** el resultado es
   `IMPORT_OUTCOME_UNKNOWN` con el id del proceso.
5. **Given** que DSpace informó que la importación terminó bien, **When** no se puede bajar el
   mapfile, **Then** la importación se informa como completada, con un aviso de que falta el
   mapfile y el id del proceso para recuperarlo.

---

### User Story 3 - La validación previa se comporta como hoy (Priority: P1)

Antes de la aprobación, el pipeline valida las credenciales y la colección, y hace la prueba en
seco. El operador recibe las mismas revisiones, con las mismas opciones, que antes del cambio.

**Why this priority**: es un movimiento de código sobre el flujo que llega a la aprobación.

**Independent Test**: los tests actuales del flujo de importación pasan con los mismos escenarios y
los mismos codes, salvo los cambios de FR-008.

**Acceptance Scenarios**:

1. **Given** una colección inexistente, **When** se valida el destino, **Then** el run se pausa y
   permite elegir otra colección.
2. **Given** DSpace caído (incluido un error `500`), **When** se agotan los reintentos de la
   validación o de la prueba en seco, **Then** el run se pausa y permite reintentar.
3. **Given** credenciales rechazadas o sin configurar, **When** se valida el destino, **Then** el run
   termina con `DSPACE_AUTH_REJECTED`.
4. **Given** una prueba en seco que falla, **When** termina, **Then** el run cierra con
   `DRY_RUN_FAILED` y el final del log de DSpace, sin pedir la aprobación.

---

### User Story 4 - Un solo cliente de DSpace para el pipeline y el MCP (Priority: P2)

El pipeline y el servidor MCP usan el mismo cliente. Quien use las tools del MCP no nota el cambio.

**Why this priority**: es el objetivo de la F3 y prepara la 023 y la 024, pero no cambia lo que ve
el operador.

**Independent Test**: el test de frontera importa el cliente sin cargar el grafo ni la plataforma;
el MCP arranca con su imagen y expone las mismas tools, con los mismos parámetros y respuestas.

**Acceptance Scenarios**:

1. **Given** el cliente nuevo, **When** corre el test de frontera, **Then** pasa.
2. **Given** el pipeline sin la carpeta del servidor MCP, **When** corren los tests unitarios de la
   importación, **Then** pasan.
3. **Given** la imagen del MCP reconstruida, **When** arranca, **Then** lista las mismas tools que
   antes.

### Edge Cases

- **Error `500` al enviar:** DSpace pudo haber creado el proceso. Es `IMPORT_OUTCOME_UNKNOWN`, como
  hoy.
- **Aceptación sin id de proceso:** `IMPORT_OUTCOME_UNKNOWN`, como hoy.
- **Sesión vencida durante la espera:** se renueva y la espera sigue. Si el nuevo login se rechaza,
  el resultado es desconocido, con el id del proceso.
- **Importación que DSpace informa como fallida:** `IMPORT_FAILED`, con el mapfile si existe, porque
  pudo haber creado parte de los ítems. El registro del envío se conserva y el lote no se reenvía.
- **Caída entre dejar el registro y enviar:** no se distingue de una caída después del envío. Se
  informa como desconocido, que es lo seguro.
- **Registros de envío de runs anteriores a esta spec:** se siguen reconociendo. No tienen el id del
  proceso, así que dan resultado desconocido.
- **No se puede guardar el id del proceso después de enviar:** la espera sigue y queda un aviso en el
  log. Si además muere el worker, el resultado es desconocido.
- **Proceso que ya terminó, o que DSpace ya borró, al retomar:** si terminó, se informa su resultado;
  si no existe más, es desconocido, con el id del proceso.
- **Falla el armado del ZIP:** ocurre antes de dejar el registro, así que no bloquea un nuevo intento.

## Requirements *(mandatory)*

### Functional Requirements

**Cliente**

- **FR-001**: El acceso a DSpace (sesión, colección, prueba en seco, importación definitiva) MUST
  vivir en `packages/clients` y cumplir su frontera. El pipeline MUST NOT importar nada de `mcps`.
- **FR-002**: El cliente MUST recibir la URL y las credenciales por parámetro. El pipeline MUST
  seguir leyéndolas en cada intento, para que una corrección se vea sin reiniciar.
- **FR-003**: El cliente MUST informar sus fallas con las excepciones de negocio de
  `packages/clients`. El grafo MUST NOT interpretar status HTTP de DSpace.

**Importación definitiva**

- **FR-004**: Las reglas de idempotencia MUST estar en el cliente: dejar registro durable antes de
  enviar, no enviar un lote ya registrado y quitar el registro solo si es seguro que DSpace no
  procesó el pedido. Un lote se identifica por la colección y el contenido del SAF, como hoy.
- **FR-005**: El cliente MUST distinguir tres resultados (completada, fallida y desconocida) e
  incluir el id del proceso siempre que lo conozca. Ante la duda MUST informar desconocida.
- **FR-006**: Una falla transitoria al consultar el proceso MUST NOT terminar la espera antes de su
  plazo. El envío MUST NOT reintentarse automáticamente ante un resultado desconocido.
- **FR-007**: El mapfile MUST guardarse cuando DSpace lo entrega, también si la importación falló. No
  poder bajarlo en la importación definitiva MUST NOT cambiar el resultado que informó DSpace, y MUST quedar como aviso en el
  log del run.

**Comportamiento visible**

- **FR-008**: Los codes, sus categorías y las opciones de revisión MUST ser los de hoy, salvo:
  - los cuatro defectos del Contexto;
  - `408` y `429`: hoy cuentan como rechazo del pedido; pasan a contar como servicio no disponible
    (y, al enviar la importación definitiva, como resultado desconocido);
  - una URL que no es la API de DSpace, o un login sin el token esperado: hoy se informa como colección
    inexistente o rompe el run; en la validación pasa a contar como servicio no disponible. Lo mismo vale
    para un `405` al consultar la colección, que hoy se informa como colección inválida;
  - un `5XX` mientras se espera la prueba en seco: hoy corta el run con `DRY_RUN_FAILED`; pasa a tolerarse
    y, si DSpace no vuelve dentro del plazo, el run se pausa como servicio no disponible.
- **FR-009**: El registro de envío MUST guardar el id del proceso apenas DSpace lo informa. Si el paso
  vuelve a correr con un lote ya enviado:
  - con el id en el registro, MUST esperar ese mismo proceso e informar su resultado real, sin enviar
    nada;
  - sin el id, MUST informar `IMPORT_OUTCOME_UNKNOWN`, como hoy.
- **FR-012**: La plataforma MUST permitir «Retomar» un run que se interrumpió durante la importación
  definitiva: si murió el worker, el run queda `interrupted` en lugar de `failed`; si el nodo lanzó una
  excepción, sigue `failed` pero retomable. El grafo MUST NOT cambiar: `ImportToDspace` sigue
  siendo un solo nodo y el conteo de pasos es el mismo.

**MCP**

- **FR-010**: El servidor MCP MUST usar el cliente de `packages/clients`, sin copia propia. Los
  nombres, parámetros y respuestas de sus tools MUST NOT cambiar, salvo que una falla de conexión con
  DSpace devuelve un error con el formato de los demás, en lugar de una excepción. Al esperar un
  proceso, las tools de importación y exportación MUST tolerar los cortes hasta que venza el plazo; si
  DSpace no volvió, el error lo dice y el estado es `UNKNOWN`. El texto que acompaña a una falla de la
  espera o de los archivos pasa a ser el status y el cuerpo de la respuesta, como en las demás tools.
- **FR-011**: La imagen del MCP MUST incluir solo lo que el cliente necesita, sin las dependencias
  del pipeline.

### Key Entities

- **Lote a importar**: un paquete SAF y su colección destino.
- **Registro de envío**: constancia, en el workspace del run, de que un lote ya se envió a DSpace, con el id
  del proceso cuando se conoce.
- **Resultado de la importación**: completada, fallida o desconocida, con el id del proceso, el
  detalle y el mapfile si existen.
- **Mapfile**: correspondencia entre cada ítem del lote y el ítem creado en DSpace.

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: En todos los puntos de interrupción probados, DSpace recibe como máximo una
  importación definitiva por lote.
- **SC-002**: El 100 % de los escenarios de falla de la tabla de la historia 2 termina con el code
  esperado y ninguno con una excepción sin traducir.
- **SC-003**: Todos los resultados desconocidos posteriores a recibir el id del proceso lo muestran.
- **SC-004**: Los tests unitarios pasan sin xfail nuevos, y los escenarios actuales del flujo de
  importación conservan sus codes, salvo los cambios de FR-008.
- **SC-005**: El pipeline no tiene ninguna dependencia de `mcps`, y hay un test que lo verifica.
- **SC-006**: El MCP expone el mismo conjunto de tools antes y después del cambio.
- **SC-007**: La documentación se publica sin errores (`mkdocs build --strict`).

## Assumptions

- **Trabajo en paralelo:** la 019 (AIRA) y la 021 (transformaciones) se hacen a la vez en otras
  ramas. Esta spec no toca `enrichment_nodes.py` ni `saf_node.py`. Los archivos compartidos
  (tablas de codes, clasificadores, perfiles, README de `packages/clients`) se cambian solo en lo
  que corresponde a DSpace.
- **Formato del SAF:** el directorio se consume tal como lo genera hoy `GenerateSafToImport`.
- **Plazos:** se mantienen los actuales: 5 minutos de espera del proceso y 7 del nodo.
- **Cuenta de DSpace:** la importación sigue usando la cuenta de servicio.
- **Protección en el MCP:** sus tools de importación no suman el registro de envío. Agregarlo
  cambiaría su comportamiento; se decide en la 033, con las tools de escritura.
- **Validación con servicios reales:** `make test-flow` se corre una vez al terminar la
  implementación, y solo después de avisarle al usuario. Ese test rechaza la aprobación, así que no
  cubre la importación definitiva.

## Decisiones

- **N4-B (2026-12-31):** no se parte `ImportToDspace` en lanzar y esperar. Guardar el id del proceso en
  el registro de envío permite retomar igual, sin cambiar el grafo, y el registro hace falta de todos
  modos para una caída durante el envío. Reemplaza el bloqueo de «Retomar» decidido en N4.

## Fuera de alcance

- Retomar un run que ya cerró con `IMPORT_OUTCOME_UNKNOWN` (por ejemplo, porque venció la espera): el
  grafo terminó y se verifica en DSpace.
- Mover `mcps/dspace_mcp` a `services/` (023) y migrarlo a Streamable HTTP o a credenciales por
  request (024, 029).
- La generación del SAF y su formato (021).
- Deshacer una importación o reanudar una parcial con las opciones `resume` o `delete` de DSpace.
- Buscar en DSpace, de forma automática, qué ítems creó una importación de resultado desconocido.
