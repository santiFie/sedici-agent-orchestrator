# Implementation Plan: Transformaciones locales

**Branch**: `feature/f3-021-local-transforms` | **Date**: 2027-01-01 | **Spec**: [spec.md](./spec.md)

## Summary

1. Escribir el generador de SAF en `packages/transforms/saf.py`, sin el CSV temporal ni la carga manual
   del script, y con los seis defectos corregidos.
2. Mover `separators.py` y los correctores de metadatos a `packages/transforms` sin cambiar su código.
3. Dejar `GenerateSafToImport` como adaptador: su perfil clasifica la excepción.
4. Hacer que `MetadataCorrections` lea y escriba el CSV como texto.
5. Finalizar con `empty_batch` un lote sin ítems nuevos.
6. Borrar `dspace-csv-archive-master`.

Los motivos y las alternativas están en [research.md](./research.md); las reglas de los datos, en
[data-model.md](./data-model.md); la interfaz, en [contracts/transforms.md](./contracts/transforms.md).

## Technical Context

**Language/Version**: Python 3.12

**Primary Dependencies**: biblioteca estándar; pandas (3.0.5) solo en los correctores de metadatos, como hoy

**Storage**: archivos del run; mismas rutas que hoy. Sin migraciones

**Testing**: pytest offline, con un paquete SAF de referencia generado con el código actual

**Target Platform**: imagen `pipeline`, que ya copia `packages/` completo. Ninguna imagen cambia

**Project Type**: monolito modular con pipeline LangGraph

**Performance Goals**: ninguno nuevo

**Constraints**: no cambiar los nodos del grafo, `PIPELINE_STEPS`, el `State` ni el catálogo de codes; paquete
idéntico byte a byte fuera de los casos de la spec

**Scale/Scope**: 3 módulos y un subpaquete en `packages/transforms`, 3 nodos, 1 clasificador, 1 tabla de codes

## Constitution Check

| Principio | Antes | Después del diseño |
|---|---|---|
| I. Aprobación humana | ✅ | ✅ el plan se aprueba antes de tocar código |
| II. Pipeline modular | ✅ | ✅ mismos nodos y `State`, y una salida con router de errores (D9); la extracción está en el alcance de la spec |
| III. Contrato de errores | ❌ el nodo captura `Exception` | ✅ solo se traduce la excepción prevista; lo demás escapa |
| IV. Tests por niveles | ✅ | ✅ unitarios offline; `make test-flow` solo con permiso |
| V. Frontera de los paquetes | ✅ | ✅ `packages/transforms` usa solo la biblioteca estándar y pandas |
| VI. Trazabilidad | ✅ | ✅ el SAF queda en la misma ruta; lo que se quita de un valor se avisa en el log |
| VII. Monolito modular | ✅ | ✅ sin cambios en la plataforma |
| IX. Configuración por entorno | ✅ | ✅ las rutas llegan por parámetro |

Sin violaciones después del diseño.

## Decisiones

**D1. Módulos.**

- `packages/transforms/saf.py`: `write_saf(csv_path, output_dir)`. Devuelve la cantidad de ítems.
- `packages/transforms/separators.py`: el archivo actual, movido con `git mv`. Ya depende solo de la
  biblioteca estándar.
- `packages/transforms/metadata_corrections/`: `base.py` y `scopus_corrector.py`, movidos con `git mv`. Conservan
  las clases, `get_corrector` y el registro por repositorio. La lectura y escritura del CSV queda en el nodo.
- `packages/transforms/errors.py`: `SafGenerationError` y `CsvReadError` (D9), sin clase base.

**D2. El generador se reescribe, no se mueve.** El original trabaja con bytes, arma los nombres a mano y
necesita un CSV temporal. El nuevo lee el CSV con el módulo `csv` y escribe los mismos bytes. La prueba de
que son los mismos es el paquete de referencia (D8).

**D3. Lectura del CSV.** Todo es texto; solo la celda vacía es un valor ausente. Se descartan las columnas
sin nombre o `Unnamed:`, y las líneas en blanco, como hoy. En una fila más corta que el encabezado, lo que
falta es vacío, como hoy. Una fila con más celdas que el encabezado es un error que nombra la fila.

Una columna sin elemento (`id`, `collection`) se omite, con un solo `WARNING` que las nombra. Hoy genera
`metadata_id.xml` con valores sin `element`, que no identifican ningún campo.

**D4. Escritura completa o nada.**

1. Armar el paquete en `<output_dir>.tmp`, al lado del destino.
2. Si algo falla, borrar el temporal. El destino queda como estaba y el run termina.
3. Si sale bien, apartar el paquete anterior como `<output_dir>.old`, renombrar el temporal y borrar el
   anterior. Si el cambio falla, el anterior vuelve a su lugar.

El destino solo se borra si está vacío o si todo lo que tiene son carpetas `item_NNN`. Si hay otra cosa, es un
error y no se borra nada: la ruta puede venir configurada a mano.

**D5. Adjuntos.**

- Se buscan en la carpeta que contiene al SAF, como hoy. La ruta resuelta, con enlaces simbólicos
  incluidos, tiene que quedar adentro.
- El nombre final es el actual: el nombre del archivo, sin la carpeta y sin acentos.
- Si el nombre ya está usado en el ítem, o es el de un archivo del paquete (`contents`, `dublin_core.xml`,
  `metadata_*.xml`), se agrega un sufijo: `ano_2.pdf`. Un `metadata_*.xml` lleva el prefijo `adjunto_`: con un
  sufijo, DSpace lo seguiría leyendo como metadatos.
- El mismo archivo mencionado dos veces en una fila se copia una sola vez.

**D6. XML.** Cada columna va al archivo de su esquema exacto: lo que está antes del primer punto. Los
caracteres que XML 1.0 no admite se quitan, también del encabezado, con un `WARNING` por ítem y campo. Las
comillas de un encabezado se escapan. El worker ya copia los
avisos de `packages/transforms` a los eventos del run, hasta 200 por tramo.

**D7. Errores.**

- `write_saf` convierte en `SafGenerationError` las fallas previstas de FR-011, incluidas las de disco
  (`OSError`). No captura nada más.
- El nodo deja escapar la excepción. Un clasificador nuevo, `classify_saf`, le asigna
  `SAF_GENERATION_FAILED` desde la tabla `TRANSFORM_CODES` de `service_codes.py`, y el perfil del nodo lo
  declara. Es el camino de la 018 y la 020.
- Cualquier otra excepción rompe la ejecución.

Un CSV sin filas en este punto es un error: el lote sin ítems nuevos ya terminó antes (D11).

**D8. Paquete de referencia.** Antes de tocar el generador se guarda en `tests/fixtures/saf_reference/` un
CSV y el paquete que genera el código actual. Cubre varios esquemas, idiomas, valores múltiples, acentos,
caracteres a escapar, saltos de línea y un adjunto. El test compara todos los archivos byte a byte.

Los correctores tienen su propia referencia en `tests/fixtures/metadata_corrections/`: un CSV y lo que
entregan hoy el corrector genérico y el de SCOPUS (FR-010).

Además se usan CSV reales que ya están versionados en `tests/data/crosswalk_dedup/`. En los tres
primeros se quitan también las columnas sin elemento, que cambian a propósito:

| CSV | Ítems | Comparación |
|---|---|---|
| `repository/sedici_input.csv` | 3 | Byte a byte con el generador actual |
| `repository/sedici_sample.csv`, sin `dcterms.*` ni `sedici2003.*` (caen en el defecto 6) | 10 | Byte a byte con el generador actual |
| `dedup_benchmarks/result-14531-Romero.csv`, sin `files` (PDFs de otra máquina) ni `sedici.description.fulltext` (`true` pasa a `True`) | 17 | Byte a byte con el generador actual |
| `repository/export_10915_all.csv`, completo | 500 | Cada valor del CSV contra el paquete nuevo, por campo y esquema. El código actual altera 503 valores |

La salida actual de los tres primeros se guarda como una lista de archivos con su hash, en
`tests/fixtures/saf_reference/real_packages.json`. `.gitignore` excluye los `*.csv`, así que hace falta una
excepción para la fixture nueva. Los CSV de fuentes externas (DOAJ, Scopus, PubMed) no sirven acá: no están en
formato SEDICI, y pasarlos requiere el servicio de crosswalk y el LLM.

**D9. `MetadataCorrections`.** Lee con `read_csv_text` (`packages/transforms/csv_text.py`), la misma lectura que
el generador de SAF. Cambio aprobado después de la revisión: pandas, aun leyendo como texto, descarta la primera
columna si todas las filas tienen una celda de más, y corta los textos en un NUL. Un CSV ilegible termina el run
con `CSV_UNREADABLE`, así que la salida del nodo pasa a usar el router de errores, como los demás. En `MetadataCorrector` se quita el
reemplazo de `"nan"` por vacío: compensaba la conversión que ya no ocurre y borraría un valor real. Por lo mismo se quitan
las comparaciones con `"nan"` de `ScopusCorrector`. Las reglas de corrección no cambian.

**D10. Limpieza.** Se borra la carpeta del script. `saf.py` conserva en su docstring la atribución a
`dspace-csv-archive`. La copia del repo no indica autor, URL ni licencia.

**D11. Lote sin ítems nuevos.** `MetadataReconciliation` escribe `reconciled.csv`, como hoy, y si no tiene filas
devuelve `build_termination("empty_batch", "EMPTY_BATCH", ...)`. El gate entre fases ya corta hacia
`FinalizePipeline`, y la plataforma ya muestra esa finalización como exitosa, «nada para importar». No cambian
nodos ni aristas. Hoy el lote vacío sigue y consume el agente del crosswalk y los servicios de exportación.

## Project Structure

### Documentation (this feature)

```text
specs/021-local-transforms/
├── spec.md
├── plan.md
├── research.md
├── data-model.md
├── quickstart.md
├── contracts/transforms.md
└── checklists/requirements.md
```

### Source Code (repository root)

```text
packages/transforms/
├── README.md, __init__.py         # se actualizan
├── csv_text.py                    # nuevo (D9)
├── errors.py                      # nuevo
├── metadata_corrections/          # viene de scripts/
├── saf.py                         # nuevo
└── separators.py                  # viene de nodes/source_to_generic/

packages/bulk_import/
├── nodes/saf_node.py              # adaptador
├── nodes/correction_node.py       # D9
├── nodes/reconciliation_node.py   # D11
├── nodes/source_to_generic/{node,helpers}.py   # solo imports
├── scripts/dspace-csv-archive-master/          # se borra
└── errors/{service_codes,classifiers,profiles}.py   # D7

tests/fixtures/saf_reference/      # nuevo
tests/fixtures/metadata_corrections/   # nuevo
tests/unit/transforms/             # nuevo: README.md, test_saf.py, test_separators.py
```

**Structure Decision**: se respeta la estructura de la F3. En `scripts/` queda solo
`crosswalk/`, que esta spec no toca.

## Tests

| Archivo | Qué verifica |
|---|---|
| `transforms/test_saf.py` (absorbe `nodes/test_saf_invariants.py`) | Referencia byte a byte (SC-003); un test por defecto (SC-002); D3 a D6; cada falla de FR-011; que un error inesperado escape; que el destino ajeno no se borre |
| `transforms/test_separators.py` (viene de `nodes/`) | Los mismos casos; cambia solo el import (SC-004) |
| `nodes/test_saf_node.py` | El nodo pasa las rutas del estado y el grafo termina con `SAF_GENERATION_FAILED` y el ítem en el mensaje |
| `nodes/test_correction_node.py` | Años, ceros iniciales, `NA` y `nan` sobreviven; correcciones seguidas del SAF, de punta a punta |
| `nodes/test_reconciliation_node.py`, `test_pipeline_gates.py` | Todo duplicado da `empty_batch`, no entra a la exportación y el run queda `completed`; con ítems nuevos no hay finalización |
| `errors/test_service_codes.py` | La tabla nueva entra en las dos guardas y su `context` es válido |
| `test_package_boundaries.py` | Sin cambios: ya recorre `packages/transforms` |

**Tests que cambian a propósito:**

- `test_generate_saf_missing_csv_reports_fatal_error` llama al nodo suelto y espera un diccionario. Pasa a
  verificar el error a través del grafo.
- Dos tests usan la función privada `_prepare_dataframe`, que desaparece. Pasan a mirar el paquete generado.

**Integración:** `subgraphs/test_export_subgraph.py` se revisa, y se corre solo si el usuario lo pide.

## Orden de trabajo y commits

1. `docs(specs): add spec 021 (local transforms)`
2. `test(saf): add a reference SAF package`: D8, contra el código actual.
3. `refactor(transforms): move the separator rules to packages/transforms`
4. `refactor(transforms): move the metadata correctors to packages/transforms`
5. `fix(saf): generate the SAF in packages/transforms without altering data`: D1 a D7 y D10.
6. `fix(corrections): keep CSV values as text`: D9.
7. `fix(reconciliation): finish with empty_batch when there is nothing new to import`: D11.
8. `docs: document the local transforms`: README de `packages/transforms` y de los tests, `mkdocs.yml`,
   `FLUJO.md`, skill `manejo-errores` y roadmap.

Los tests unitarios quedan en verde en cada commit. El agente `code-reviewer` revisa con este plan antes de
los commits 5 y 6. Los commits se hacen solo cuando el usuario los pide.

## Riesgos

- **R1. Un texto `NA` todavía se pierde antes.** `MetadataReconciliation` lee sus CSV con las reglas de pandas,
  que toman `NA` como vacío, y su lógica depende de eso para completar huecos. La spec cubre desde el CSV
  listo para SEDICI, así que este caso queda corregido solo en ese tramo. Años e identificadores no tienen el
  problema, porque ese nodo ya lee como texto. Conviene un issue aparte.
- **R2. Adjuntos en la plataforma.** El SAF está en `artifacts/` y los adjuntos se buscan ahí, donde la web no
  deja ninguno. Una fuente con la columna `files` cargada termina en error, igual que hoy.
- **R3. Validación de DSpace.** No se probó cómo trata DSpace real los nombres con sufijo. Son nombres ASCII
  comunes y el dry-run los valida antes de la aprobación, salvo que se excluyan los adjuntos.

## Complexity Tracking

Sin violaciones que justificar.
