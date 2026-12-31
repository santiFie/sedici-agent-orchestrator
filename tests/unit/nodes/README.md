# Pruebas Unitarias de Nodos LangGraph — `tests/unit/nodes/`

[← Volver a tests/unit/](../README.md)

---

## 🎯 Propósito y Finalidad

El directorio `tests/unit/nodes/` contiene las pruebas de aislamiento unitario para cada uno de los nodos individuales que componen el grafo principal y los subgrafos de LangGraph (`packages/bulk_import/nodes/`).

En la arquitectura de LangGraph, un nodo es una función o ejecutable que recibe el estado del pipeline (`State`) y devuelve un diccionario con las mutaciones que deben aplicarse a dicho estado. Estas pruebas garantizan que cada nodo:
1. Realice sus operaciones de procesamiento de manera aislada.
2. Maneje adecuadamente los estados de entrada incompletos o atípicos.
3. No mute directamente el estado recibido, retornando en su lugar el diccionario de actualización correspondiente.
4. Capture excepciones y registre errores en `node_errors` sin interrumpir descontroladamente el runtime salvo ante condiciones fatales.

---

## 🔍 Qué se Evalúa

Se prueban de forma exhaustiva los nodos de los 4 subgrafos del pipeline a través de los siguientes archivos de test:

| Archivo de Test | Módulo Evaluado | Responsabilidad del Nodo | Invariantes Clave Verificadas |
|:---|:---|:---|:---|
| `test_setup_node.py` | `setup_nodes.py` | Inicialización del espacio de trabajo y directorios temporales | Creación de paths en `workspace_dir`, validación de parámetros iniciales |
| `test_ingest_nodes.py` | `ingest_nodes.py` | Bifurcación entre entrada directa por CSV o ingesta de PDFs desde MinIO; fallas por PDF y lote sin PDFs (H9, D7) | Enrutamiento condicional según `input_source_type`; reintento por PDF de lo transitorio, cuarentena con su code (`PDF_EXTRACTION_FAILED`, `PDF_EXTRACTION_TIMEOUT`, `PDF_OBJECT_MISSING`, `PDF_SERVICE_UNAVAILABLE`), credenciales del extractor como fatal, bugs que no van a la cuarentena y cancelación de los PDFs en vuelo; `ErrorReview[PDFIngest]` con `change_location`, `confirm_empty` y `abort` en un grafo con checkpointer |
| `test_curation_nodes.py` | `curation_nodes.py` | Curación de metadatos extraídos de PDFs con anomalías | Aplicación de correctores programáticos y triaje de anomalías |
| `test_crosswalk_nodes.py` | `pipeline_nodes.py` | Mapeo conceptual de fuente a esquema genérico | Validación de configs JSON e invocación de `CrosswalkClient` mockeado |
| `test_dedup_node.py` | `pipeline_nodes.py` | Invocación del servicio de deduplicación de registros | Manejo de IDs duplicados, umbrales de similitud y registro de métricas |
| `test_reconciliation_node.py` | `pipeline_nodes.py` | Reconciliación de ítems duplicados y merge de campos | Priorización de metadatos locales de SEDICI sobre la fuente externa |
| `test_enrichment_nodes.py` | `enrichment_nodes.py` | Enriquecimiento con AIRA, simulada sobre HTTP (`tests/fixtures/fake_aira.py`) | Diferencias aceptadas con los enriquecedores anteriores (C1–C10), estadísticas que suman el total, archivo de resultados y reanudación por tanda |
| `test_source_doi_columns.py` | `source_to_generic/` | Columnas `inferred_*` que el agente de crosswalk pide por DOI | Cada fila recibe los datos de su DOI; si AIRA no responde, el agente recibe el error y el CSV no cambia |
| `test_suggest_matches.py` | `enrichment_nodes.py`, `sanitizer_node.py` | Sugerencias de `/resolve` para el revisor (spec 019) | Una sugerencia nunca se escribe en los metadatos; qué pasa con cada fila según su identificador y sus datos; columnas `enriquecido_*` y `sugerencia_*`, que se descartan al reimportar |
| `test_enrichment_rules.py` | `enrichment_rules.py` | Reglas puras: qué se consulta y qué se escribe | El ISBN de un libro no se aplica a sus capítulos; comparación de títulos con pares reales |
| `test_enrichment_regression.py` | `enrichment_nodes.py` y los nodos siguientes | Red de regresión del cambio a AIRA (spec 019): qué garantiza el enriquecimiento, sin nombrar al servicio que consulta | No pisa valores, no mezcla filas, no toca el CSV si falla, el dato completado llega al CSV reconciliado y el título, al SAF. Al cambiar de servicio solo se reescribe su adaptador |
| `test_map_to_sedici_format_node.py` | `export_nodes.py` | Transformación del esquema genérico al esquema SEDICI | Validación de columnas destino y dialectos de salida; con enriquecimiento, una fila sin título corta el run antes del SAF (`SEDICI_TITLE_MISSING`) |
| `test_correction_node.py` | `export_nodes.py` | Correcciones finales de metadatos institucionales | Normalización de fechas, mapeo de tipologías y licencias Creative Commons |
| `test_saf_node.py` | `export_nodes.py` | Empaquetado en estructura Simple Archive Format (SAF) | Generación de `dublin_core.xml`, `metadata_sedici.xml` y `contents` |
| `test_sanitizer_node.py` | `sanitizer_node.py` | `PreDedupSanitizer`: deja los CSV para el Deduplicador en un estado que el backend acepta, sin inventar metadatos | Ver la sección *PreDedupSanitizer* más abajo |
| `test_dedup_input_rules.py` | `dedup_input_rules.py` | Réplica de la validación de `csv_to_list` del Deduplicador (`develop`) | Cada error E1–E7 del backend, con su fila y su campo |
| `test_dedup_review.py` | `dedup_review.py` | Opciones y evidencia de `ErrorReview[Deduplicate]` | CSV manual validado (backend y mismos `id`), copia anterior guardada como `.bak-N`, fila rechazada tal como se envió |
| `test_separators.py` | `source_to_generic/separators.py` | Lógica determinista de los separadores multivalor | Misma semántica que el motor (`re.sub`), filas con varios autores primero, tres señales de la heurística |
| `test_source_crosswalk_retry.py` | `source_to_generic/` | Generación del config fuente → genérico | `required=false`, reintento que conserva lo válido, fallos del LLM y del servicio que no se ocultan, `SeparatorRegexReview` desde la Fase 4 |
| `test_target_crosswalk_agent.py` | `target_crosswalk_agent.py` | Agente generador de configuraciones de crosswalk hacia SEDICI | Inferencia mockeada del esquema destino y validación de reglas |
| `test_termination_node.py` | `termination_node.py` | Cierre del pipeline (`FinalizePipeline`) y helpers de finalización | `pipeline_status` según la finalización, cierre como `unresolved` del error abierto, conservando su code (H4), y fase asignada a cada nodo |

### Fixtures Reutilizables (`conftest.py`):
- `base_state`: Diccionario de estado mínimo con campos estándar (`source_name`, `workspace_dir`, etc.).
- `make_csv`: Helper para sintetizar archivos CSV en memoria/disco temporal (`tmp_path`).
- `mock_crosswalk_client`: Mock preconfigurado que devuelve bytes CSV transformados.
- `mock_deduplicator_client`: Mock que emula la respuesta del microservicio de deduplicación.

---

## 🧹 PreDedupSanitizer

El sanitizer garantiza que los dos CSV que se envían al Deduplicador pasan su validación, sin inventar metadatos. Separa tres archivos:

| Archivo | Para qué | Qué se le puede hacer |
|:---|:---|:---|
| Fuente saneada (`sanitized_source_csv_path`) | Metadatos que se reconcilian e importan | Solo correcciones verdaderas (fecha inequívoca, tipo inferido con evidencia), sin las filas en cuarentena y con la columna `dedup_row_id` |
| Genérico (`generic_source_csv_path`) | Comparar y propagar el enriquecimiento | `id` = clave de fila y las mismas correcciones. Se escribe en un archivo aparte (`<genérico>_sanitized.csv`) y el estado pasa a apuntar a él: el original no cambia y el nodo se puede repetir (H7) |
| Copias para el Deduplicador (`dedup_source_csv_path`, `dedup_sedici_csv_path`) | Solo pasar la validación del backend | Proyección de columnas, sin separadores de línea, celdas truncadas y, solo en la de SEDICI, placeholders |

`test_sanitizer_node.py` verifica en todos los casos estas invariantes:
- las dos copias pasan `validate_file` (la réplica de `test_dedup_input_rules.py`);
- el CSV de origen no cambia;
- ninguna corrección tiene `row_id="nan"` ni el valor `"Desconocido"`, y la columna `doi` no se toca;
- `pending_to_review.csv` conserva lo que ya tenía, y repetir el nodo no duplica filas.

Y estos resultados:

| Caso | Resultado |
|:---|:---|
| Fecha `2021-May`, `June 1999`, `[1999]` | Se normaliza (`2021-05`, `1999-06`, `1999`) |
| `Mar del Plata, 2010`, `1991 / 1993` | Queda intacta: el backend la acepta |
| Fecha `-`, `s/f`, `n.d.` o vacía sin año en `citation` | Cuarentena (*Sin fecha*) |
| Autor vacío, `de la` o `\|\|` | Cuarentena (*Sin autor válido*) |
| Título vacío / tipo sin evidencia | Cuarentena (*Sin título* / *Sin tipo documental*) |
| ID vacío o duplicado | Clave `item_N` en `dedup_row_id`; la columna de ID original no cambia |
| Falta `title`, `author` o `date`, o todo el lote cae por el mismo motivo | `SANITIZER_SCHEMA_INCOMPLETE` (fatal) |
| Fuente ilegible | `SANITIZER_INPUT_UNREADABLE` (fatal) |
| Fuente con otra cantidad de filas que el genérico | `SourceMisalignedError`: es un bug de un nodo anterior y rompe la ejecución (H6) |
| Una copia sigue sin pasar la réplica | `SANITIZER_PREFLIGHT_FAILED` (fatal), antes de llamar al backend |

---

## 🚀 Cómo Ejecutar los Tests

```bash
# Ejecutar todas las pruebas unitarias de nodos
pytest tests/unit/nodes/ -v

# Ejecutar pruebas de un nodo en particular
pytest tests/unit/nodes/test_saf_node.py -v
pytest tests/unit/nodes/test_reconciliation_node.py -v

# Ejecutar mostrando salidas de logs capturadas
pytest tests/unit/nodes/ -v --log-cli-level=INFO
```

---

## 📦 Dependencias y Costos

- **Dependencias de Red:** 0 llamadas de red (aislamiento total con mocks).
- **Contenedores Docker:** No se requiere ningún contenedor levantado.
- **Tiempo Estimado de Ejecución:** ~3 a 5 segundos.
- **Costo en Tokens:** **$0.00**.
