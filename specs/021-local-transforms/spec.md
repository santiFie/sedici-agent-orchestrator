# Feature Specification: Transformaciones locales

**Feature Branch**: `feature/f3-021-local-transforms`
**Created**: 2027-01-01
**Status**: Aprobada
**Input**: Roadmap, F3, spec 021. SAF y separación de autores y temas en `packages/transforms`
(`DataFrameEnricher` se eliminó en la 019).

## Contexto

Tres transformaciones del pipeline no hablan con ningún servicio, pero hoy solo se pueden usar desde
el grafo:

- **Generación del SAF** (el paquete que DSpace importa): es un script suelto que el nodo
  `GenerateSafToImport` carga a mano desde una carpeta, con un CSV temporal de por medio. El nodo
  captura cualquier excepción, así que un bug se ve igual que un dato inválido.
- **Separación de autores y temas**: las reglas que eligen muestras, proponen separadores y detectan
  si uno parte mal los valores están dentro del agente que genera el crosswalk de la fuente.

- **Corrección de metadatos por repositorio** (separadores, idiomas y reglas de SCOPUS): es una biblioteca
  sobre tablas, sin relación con el grafo, guardada en una carpeta de scripts.

La F3 las lleva a `packages/transforms`, para usarlas y probarlas sin el grafo.

Además, el código actual tiene defectos que alteran los datos antes de importarlos. Los seis se
reprodujeron el 2027-01-01 ejecutando los nodos con CSV de prueba:

1. **Valores numéricos y lógicos alterados:** si alguna fila no tiene año, `2024` se publica como
   `2024.0`. Un ISSN `01234567` pierde el cero inicial y `true` pasa a `True`. Ocurre al leer el CSV en `MetadataCorrections` y otra vez en
   `GenerateSafToImport`.
2. **Textos borrados:** un valor que es literalmente `NA` se toma como vacío y desaparece.
3. **XML inválido:** un carácter de control en un título genera un paquete ilegible, y el nodo informa
   éxito.
4. **Restos de una generación anterior:** si la carpeta de salida ya tiene ítems, los que sobran quedan
   en el paquete y se importarían.
5. **Adjuntos perdidos o rechazados:** dos archivos cuyos nombres solo difieren en los acentos se pisan
   sin aviso. Un archivo en una subcarpeta, o un workspace con acentos en la ruta, hace fallar todo el
   lote.
6. **Metadatos en el esquema equivocado:** si el nombre de un esquema empieza con el de otro, sus campos se
   escriben en los dos. Un `dcterms.*` sale también como `dc.*`, y un `sedici2003.*`, como `sedici.*`.

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Lo que se importa es lo que decía el CSV (Priority: P1)

El operador aprueba un lote y los metadatos que llegan al paquete SAF son los del CSV listo para
SEDICI, sin cambios de formato, valores perdidos ni ítems de más.

**Why this priority**: el paquete se publica en un repositorio institucional. Un año `2024.0` o un ISSN
incompleto no detienen la ejecución, y nadie los ve hasta que están publicados.

**Independent Test**: se pasan CSV con cada caso del Contexto por las correcciones y la generación del
SAF, y se comparan los valores del paquete con los del CSV.

**Acceptance Scenarios**:

1. **Given** un lote con años enteros y una fila sin año, **When** se corrigen los metadatos y se genera
   el SAF, **Then** los años quedan como `2024` y la fila sin año no tiene ese campo.
2. **Given** un identificador con ceros iniciales o un valor `NA`, **When** se genera el SAF, **Then** el
   paquete contiene el texto exacto.
3. **Given** un título con un carácter que XML no admite, **When** se genera el SAF, **Then** el paquete
   es legible, el resto del título se conserva y el log avisa qué ítem y campo cambiaron.
4. **Given** una carpeta de salida con ítems de una generación anterior, **When** se vuelve a generar,
   **Then** el paquete contiene solo los ítems del CSV actual.
5. **Given** un CSV con campos `dc.*`, `dcterms.*` y `sedici.*`, **When** se genera el SAF, **Then** cada
   campo aparece solo en su esquema.

---

### User Story 2 - Los lotes que hoy salen bien no cambian (Priority: P1)

Para un CSV que no cae en los defectos del Contexto, el paquete es idéntico al de hoy. Los separadores
elegidos y las revisiones que recibe el operador también.

**Why this priority**: es sobre todo un movimiento de código; un cambio no buscado en la separación de
autores afecta a todos los registros de una fuente.

**Independent Test**: se genera el SAF de un CSV de referencia antes y después del cambio y se comparan
los archivos. Los tests actuales de separadores pasan cambiando solo los imports.

**Acceptance Scenarios**:

1. **Given** un CSV de referencia sin los casos del Contexto, **When** se genera el SAF, **Then** los
   archivos y su contenido son los mismos, byte a byte.
2. **Given** las columnas de autores y temas de los tests actuales, **When** se evalúan los separadores,
   **Then** las muestras, los candidatos, los problemas detectados y los textos son los mismos.

---

### User Story 3 - El operador entiende por qué no se pudo generar el paquete (Priority: P2)

Si el SAF no se puede generar por un problema de los datos o del disco, el run termina con
`SAF_GENERATION_FAILED` y dice qué ítem y qué archivo lo causaron. Un bug no se disfraza de ese error.

**Why this priority**: el error ya corta el run antes de tocar DSpace; falta que sirva para corregirlo.

**Independent Test**: se fuerza cada falla prevista y se revisan el code y el mensaje. Se fuerza una
excepción inesperada y se verifica que no se convierta en `SAF_GENERATION_FAILED`.

**Acceptance Scenarios**:

1. **Given** una fila que menciona un adjunto inexistente, **When** se genera el SAF, **Then** el run
   termina con `SAF_GENERATION_FAILED` y el mensaje nombra el ítem y el archivo.
2. **Given** un lote donde la deduplicación no deja ningún ítem nuevo, **When** termina la
   reconciliación, **Then** el run finaliza con `empty_batch` («nada para importar»), que no es un error, y
   no sigue hacia la exportación.
3. **Given** un adjunto que apunta fuera de la carpeta que contiene al SAF, **When** se genera el SAF,
   **Then** no se copia y el run termina con `SAF_GENERATION_FAILED`.
4. **Given** un lote con ítems nuevos cuyo CSV para SEDICI llega sin filas, **When** se genera el SAF,
   **Then** el run termina con `SAF_GENERATION_FAILED`: los registros se perdieron en el camino.

---

### User Story 4 - Las transformaciones se usan sin el grafo (Priority: P2)

Quien desarrolla otro adaptador (la plataforma, el agente de la F4) genera un SAF, evalúa un
separador o corrige metadatos sin cargar LangGraph ni el pipeline.

**Why this priority**: es el objetivo de la F3, pero no cambia lo que ve el operador.

**Independent Test**: el test de frontera importa todo `packages/transforms` en un proceso limpio.

**Acceptance Scenarios**:

1. **Given** las tres transformaciones en `packages/transforms`, **When** corre el test de frontera,
   **Then** pasa.
2. **Given** una excepción pública nueva en `packages/transforms`, **When** no tiene un code asignado,
   **Then** falla el test que ya lo exige para los clientes.

### Edge Cases

- **Adjuntos con el mismo nombre final** (por acentos o por venir de subcarpetas distintas): se incluyen
  todos, con nombres distintos, y `contents` los lista.
- **Fila sin adjuntos:** `contents` queda vacío, como hoy.
- **Valor vacío entre separadores** (`A || || B`): hoy genera un metadato vacío; pasa a omitirse.
- **Idioma con región** (`dc.title[pt-BR]`): hoy se recorta a `pt`; se conserva completo.
- **Fila más corta que el encabezado:** lo que falta cuenta como vacío, como hoy.
- **Columna sin elemento** (`id`, `collection`): hoy genera un metadato que no identifica ningún campo. Pasa
  a omitirse, con un aviso en el log.
- **Columnas de índice sobrantes** (`Unnamed: 0` o sin nombre): se descartan, como hoy.
- **Falla a mitad de la generación:** no queda un paquete parcial que parezca completo.
- **Más de 999 ítems:** la numeración sigue (`item_1000`), como hoy.

## Requirements *(mandatory)*

### Functional Requirements

**Ubicación**

- **FR-001**: La generación del SAF, las reglas deterministas de separación de autores y temas y los
  correctores de metadatos MUST vivir en `packages/transforms` y cumplir su frontera. MUST NOT quedar otra copia en
  `packages/bulk_import`.
- **FR-002**: Los nodos `GenerateSafToImport` y `MetadataCorrections` MUST limitarse a leer el estado y los
  archivos, llamar a la transformación y dejar que el grafo traduzca sus errores. Los nodos del grafo, sus pasos y el `State` MUST NOT cambiar.
- **FR-003**: La elección del separador con LLM, los regex aprobados por el operador y las revisiones
  humanas MUST seguir en el grafo y usar las reglas de `packages/transforms`.

**Generación del SAF**

- **FR-004**: Todo valor del CSV MUST llegar al paquete como texto, sin conversiones de tipo. Solo una
  celda vacía cuenta como ausente. `MetadataCorrections` MUST cumplir la misma regla.
- **FR-005**: Los XML del paquete MUST ser siempre válidos. Los caracteres que XML no admite MUST
  quitarse, con un aviso en el log que nombre el ítem y el campo.
- **FR-006**: El paquete MUST contener exactamente un ítem por fila del CSV, sin restos de generaciones
  anteriores ni paquetes parciales ante una falla.
- **FR-007**: Cada metadato MUST escribirse solo en el archivo de su esquema.
- **FR-008**: Todos los adjuntos de una fila MUST quedar en su ítem y en `contents`, con nombres únicos.
  Un adjunto fuera de la carpeta que contiene al SAF MUST NOT copiarse.
- **FR-009**: Fuera de los casos del Contexto y de los Edge Cases, el paquete MUST ser idéntico al de
  hoy.

**Separación y corrección**

- **FR-010**: Las reglas de separación MUST dar los mismos resultados que hoy. Las de corrección también, salvo
  que dejan de alterar valores (FR-004).

**Errores**

- **FR-011**: Las fallas previstas (CSV inexistente, ilegible o sin filas, adjunto inexistente o fuera de
  la carpeta, error de disco) MUST informarse con una excepción propia de `packages/transforms`, que el
  grafo traduce a `SAF_GENERATION_FAILED`. Si el CSV ya no se puede leer al corregir los metadatos, el code es
  `CSV_UNREADABLE`. Los dos son fatales y no se agregan codes.
- **FR-012**: Una excepción no prevista MUST NOT convertirse en `SAF_GENERATION_FAILED`: el run falla
  como ante cualquier otro bug.
- **FR-013**: Si la deduplicación no deja ítems para importar, `MetadataReconciliation` MUST finalizar el
  lote con `empty_batch`, como ya hace el sanitizer, antes de usar el LLM y los servicios de la exportación.

### Key Entities

- **CSV listo para SEDICI**: una fila por ítem; las columnas son metadatos (`esquema.elemento.calificador[idioma]`)
  más `files`, con los adjuntos.
- **Paquete SAF**: una carpeta por ítem, con un XML por esquema, los adjuntos y el archivo `contents`.
- **Evaluación de un separador**: celdas evaluadas y problemas encontrados (valores sin separar, nombres
  partidos, texto perdido).

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: En los CSV de prueba, el 100 % de los valores del paquete coincide con el CSV, salvo los
  caracteres que XML no admite.
- **SC-002**: Los seis defectos del Contexto tienen un test que falla con el código actual y pasa con el
  nuevo.
- **SC-003**: El paquete del CSV de referencia es idéntico, byte a byte, antes y después del cambio.
- **SC-004**: Los tests unitarios pasan sin xfail nuevos, y los de separadores cambian solo los imports.
- **SC-005**: `packages/transforms` se importa completo sin cargar el grafo ni la plataforma.
- **SC-006**: La documentación se publica sin errores (`mkdocs build --strict`).

## Assumptions

- **Defectos dentro del alcance:** se corrigen en esta spec, como se hizo en la 020. Dejarlos obligaría a
  copiar al paquete nuevo un comportamiento que altera datos.
- **Correctores de metadatos:** el roadmap no los incluía. Se suman porque esta spec ya toca ese código. Se
  mueven sin cambiar sus reglas; lo que cambia es cómo se lee el CSV.
- **Script original:** la carpeta `dspace-csv-archive-master` se elimina, incluido su comando de consola,
  que nada del repo usa. Se conserva la atribución al proyecto original.
- **Adjuntos:** la importación los excluye por defecto, pero el paquete los incluye y el operador puede
  activarlos. Por eso se corrigen igual.
- **Ítems ya publicados:** si hubo importaciones con años `2024.0` o ISSN recortados, corregirlas en
  SEDICI es un trabajo aparte.
- **Validación con servicios reales:** `make test-flow` se corre una vez al terminar la implementación, y
  solo después de avisarle al usuario.

## Decisiones

- **Lote sin ítems (2027-01-01):** finaliza con `empty_batch`. Se detecta en la reconciliación, no en el SAF:
  ahí se sabe que el motivo es la deduplicación. Más adelante, un CSV vacío es una pérdida de datos y sigue
  siendo un error.
- **Correctores de metadatos (2027-01-01):** pasan a `packages/transforms`. Son transformaciones locales, y el
  paquete no tiene que ser genérico, sino independiente del grafo.

## Fuera de alcance

- Mover los correctores de texto (`text_fixers.py`) o las reglas del enriquecimiento.
- Cambiar la heurística de separadores, sus umbrales o los prompts.
- Mostrar el contenido del SAF antes de aprobar (045).
- La importación en DSpace (020) y la extracción de PDFs (022).
