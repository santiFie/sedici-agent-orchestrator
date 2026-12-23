# Pruebas de Integración de Subgrafos — `tests/integration/subgraphs/`

[← Volver a tests/integration/](../README.md)

---

## 🎯 Propósito y Finalidad

El directorio `tests/integration/subgraphs/` contiene las pruebas de integración para los tres subgrafos modulares que componen la arquitectura de LangGraph en `packages/bulk_import/subgraphs/`:
1. **`IngestSubgraph` (`test_ingest_subgraph.py`):** Normalización de la fuente de entrada y bifurcación entre CSVs planos e ingesta de documentos PDF desde MinIO.
2. **`CrosswalkDedupSubgraph` (`test_crosswalk_dedup_subgraph.py`, `test_crosswalk_dedup_sanitizer_e2e.py` y `test_crosswalk_dedup_error_review.py`):** Mapeo conceptual al esquema genérico, saneamiento previo a la deduplicación, deduplicación contra el repositorio local, reconciliación de atributos y revisión humana (`ErrorReview[Deduplicate]`) de los errores que no se pueden resolver solos.
3. **`ExportSubgraph` (`test_export_subgraph.py`):** Mapeo al esquema SEDICI, saneamiento institucional, empaquetado en Simple Archive Format (SAF) e importación en DSpace.

Estas pruebas aseguran que la **topología de grafos compilada**, los **enrutadores condicionales** y los **efectos de estado** entre nodos funcionen de extremo a extremo dentro de cada subgrafo.

---

## 🔍 Qué se Evalúa

### 1. IngestSubgraph (`test_ingest_subgraph.py`)
- **Topología del Grafo:** Verificación de aristas entre `SetupWorkspace`, bifurcación condicional y nodos de ingesta.
- **Rama CSV:** Verificación de paso directo y validación de columnas obligatorias cuando `input_source_type="csv"`.
- **Rama PDF/MinIO:** Verificación del flujo de descarga desde buckets de MinIO, extracción de metadatos vía MCP y normalización a `source_from_pdfs.csv`.

### 2. CrosswalkDedupSubgraph (`test_crosswalk_dedup_subgraph.py`)
- **Topología y Routers:** Presencia de nodos clave (`GenerateSourceCrosswalkConfig`, `MapSourceToGeneric`, `BypassSourceCrosswalk`, `Deduplicate`, `MetadataReconciliation`) y enrutador condicional `route_source_crosswalk`.
- **Flujo Completo Rama CSV con Servicios Reales:** Invocación del agente LLM (`FallbackLLM`), generación de configuración JSON, llamada a la API REST de Crosswalk (`http://localhost:8000`), llamada al servicio asíncrono de Deduplicación y reconciliación de duplicados.
- **Bypass de Crosswalk para PDFs:** Verificación de que la salida curada de PDFs salte la inferencia de crosswalk y se dirija directamente al esquema genérico.

### 3. Sanitizer de punta a punta (`test_crosswalk_dedup_sanitizer_e2e.py`)
Corre DOAJ por el subgrafo real (crosswalk, sanitizer, Deduplicador y reconciliación) contra el backend `develop`. El config de la fuente viene en el estado, así que no se llama al LLM. Verifica:
- que las correcciones verdaderas (`2021-May` → `2021-05`) lleguen al CSV reconciliado, también en las filas sin DOI;
- que no se inventen metadatos (`item_N` en `doi`, `"Desconocido"`) ni llegue la columna de clave de fila (`dedup_row_id`);
- que las filas sin fecha se agreguen a `pending_to_review.csv` sin pisar lo que dejó la curación;
- que el CSV de origen no cambie y que el flujo no pase por ninguna revisión humana.

### 4. Abstenciones (HITL) de la deduplicación (`test_crosswalk_dedup_error_review.py`)
Reemplaza a los tests del agente LLM de recuperación, que se eliminó. Cada error del Deduplicador termina donde corresponde:

| Escenario | Code | Camino |
|:---|:---|:---|
| `400` de datos en `csv_file2` (copia de la fuente alterada después del sanitizer) | `DEDUP_DATA_REJECTED` | `ErrorReview` con archivo, fila y campo; un CSV manual inválido se vuelve a preguntar y uno válido resuelve |
| Mismo `400`, el operador cancela | `DEDUP_DATA_REJECTED` | `human_abort`, sin reconciliación |
| `400` en `csv_file1` (copia de SEDICI) | `DEDUP_DATA_REJECTED` | la evidencia apunta a `dedup_sedici.csv` y el CSV manual con `target=csv_file1` resuelve |
| Job `CANCELLED` (`PATCH` real) | `DEDUP_JOB_FAILED` | `ErrorReview` con `retry_later`, que termina el flujo |
| Credenciales inválidas | `DEDUP_AUTH_REJECTED` | fatal, sin revisión |

El arnés compartido está en `crosswalk_dedup_harness.py`: compila el subgrafo real dentro de un padre con `FinalizePipeline` e `InMemorySaver` y reemplaza solo `GenerateSourceCrosswalkConfig`.

> [!WARNING]
> El backend puede perder un `PATCH` de cancelación por una carrera; el test de `CANCELLED` repite el escenario hasta 8 veces. Corre con `astream(subgraphs=True)`, como el servidor de LangGraph. Cubre también la mitigación de un bug de LangGraph que podía perder la pausa de la revisión (ver §10.4 del informe de errores del Deduplicador).

### 5. ExportSubgraph (`test_export_subgraph.py`)
- **Topología de Exportación:** 5 nodos en pipeline lineal (`GenerateSediciTargetConfig` → `MapToSediciFormat` → `MetadataCorrections` → `GenerateSafToImport` → `ImportToDspace`).
- **Salud de Servicios y JWT:** Autenticación automática contra Crosswalk API y endpoints REST de DSpace.
- **Dry-Run:** Generación completa del paquete SAF y validación sintáctica contra DSpace con flag `-v` (sin escribir en base de datos).
- **Importación Real:** Ingesta persistente en colección de prueba, captura de identificadores en `mapfile.txt` y verificación vía consulta REST.
- **Bypass Determinista e Idempotencia:** Reutilización de configuraciones de destino sin invocar al LLM si el esquema ya es canónico o fue computado previamente.

---

## 🚀 Cómo Ejecutar los Tests

```bash
# Ejecutar todas las pruebas de integración de subgrafos
pytest tests/integration/subgraphs/ -v

# Ejecutar el subgrafo de Exportación
pytest tests/integration/subgraphs/test_export_subgraph.py -v

# Ejecutar el saneamiento y las revisiones humanas de la deduplicación (backend develop levantado)
pytest tests/integration/subgraphs/test_crosswalk_dedup_sanitizer_e2e.py tests/integration/subgraphs/test_crosswalk_dedup_error_review.py -v

# Ejecutar únicamente validación de topología sin llamar servicios
pytest tests/integration/subgraphs/ -k "Topology" -v
```

---

## 📦 Dependencias y Costos

- **Servicios Docker Requeridos:**
  - Microservicio de Crosswalk y Deduplicación en `http://localhost:8000`.
  - Instancia DSpace 7+ Sandbox en `http://localhost:8080/server` (para tests de exportación real).
  - Instancia MinIO en `http://localhost:9003` (para rama PDF de ingesta).
- **Consumo de Tokens:** ~$0.01 a $0.03 si se ejecutan las pruebas completas con LLM real activado.
- **Tiempo Estimado de Ejecución:** ~30 a 70 segundos.
