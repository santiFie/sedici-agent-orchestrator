# Pruebas Unitarias — `tests/unit/`

[← Volver a tests/](../README.md)

---

## 🎯 Propósito y Finalidad

El directorio `tests/unit/` aloja las pruebas unitarias del pipeline de importación masiva. Su objetivo primordial es garantizar la **corrección lógica interna**, la **robustez ante casos borde** y la **integridad de las transformaciones de datos** a nivel de componentes individuales y funciones puras, sin depender de servicios externos.

### Principios Rectores:
1. **Determinismo Absoluto:** Las pruebas deben arrojar el mismo resultado idéntico en cada ejecución, sin depender de estados compartidos, latencia de red ni variación estocástica de LLMs.
2. **Alta Velocidad (< 10 segundos):** La totalidad de la suite unitaria debe ejecutarse en menos de 10 segundos para habilitar ciclos rápidos de desarrollo y TDD (Test-Driven Development).
3. **Cero Red (Offline):** Ningún test unitario puede establecer conexiones HTTP/TCP externas. Toda comunicación externa debe ser interceptada con mocks (`unittest.mock.patch`, MagicMock).
4. **Cero LLM Real:** Los agentes y nodos con componentes de lenguaje deben ser evaluados con respuestas estructuradas sintéticas o invocaciones mockeadas.

---

## 🔍 Qué se Evalúa

La suite unitaria abarca los siguientes dominios arquitectónicos:

- **Estructura y Topología de Grafos (`test_graph_structure.py`):** Validación de la compilación de `StateGraph`, presencia de nodos obligatorios y consistencia de las aristas.
- **Flujo de importación a DSpace (`test_dspace_import_flow.py`):** Validación de credenciales y colección con HITL, *dry-run* obligatorio y aprobación antes de la importación definitiva (hallazgo H2): las credenciales se releen del `.env` al reintentar, una colección inválida o inexistente se puede cambiar, DSpace caído pausa el run (también durante el *dry-run*), las credenciales rechazadas son fatales y ningún fallo de la importación queda en silencio. Al repetir o retomar `ImportToDspace`, DSpace recibe un solo envío (spec 020). DSpace se simula a nivel HTTP, con el cliente real. La aprobación muestra el resumen del lote (filas de la fuente, PDFs en cuarentena, filas para revisión manual, duplicados descartados y enriquecimiento).
- **Ejecución fuera de LangGraph Server (`test_graph_checkpointer.py`, H10):** el grafo padre real con `create_graph(InMemorySaver())` se pausa en el HITL de un subgrafo y se reanuda en el mismo thread hasta `FinalizePipeline`; sin checkpointer la pausa no se puede reanudar.
- **HITL deterministas al reanudar (`test_hitl_resume_determinism.py`):** `ErrorReview[Deduplicate]` y `SeparatorRegexReview` en nodos propios (hallazgo H3): al reanudar no se vuelve a llamar al LLM, se aplica la propuesta que vio el operador, un *abort* nunca se descarta y las respuestas inválidas vuelven a preguntar.
- **Gates entre fases (`test_pipeline_gates.py`):** Corte del pipeline cuando un subgrafo termina con un error sin resolver o con una finalización (hallazgo H1): la fase siguiente no se ejecuta, el cierre fija `pipeline_status` y los errores inesperados siguen propagándose.
- **Transformaciones de Metadatos (`test_source_to_generic.py`, `test_target_crosswalk_agent.py`):** Mapeo de columnas fuente al esquema canónico y al formato SEDICI mediante funciones locales y heurísticas.
- **Componentes Especializados (Subdirectorios):**
  - **[clients/](clients/README.md):** Manejo de resiliencia HTTP, parsing de respuestas, manejo de JWT y pruebas aisladas de clientes de deduplicación y crosswalk (`test_crosswalk_client.py`, `test_deduplicator_client.py`).
  - **[nodes/](nodes/README.md):** Aislamiento de cada uno de los 13+ nodos LangGraph mediante inyección de mocks, validación de invariantes del paquete SAF (`test_saf_invariants.py`) y comportamiento de `test_target_crosswalk_agent.py`.
  - **[tools/](tools/README.md):** Motores locales de crosswalk y transformaciones CSV (`CsvHandler`, `Crosswalk`, deduplicador).
  - **[utils/](utils/README.md):** Text fixers deterministas, detectores heurísticos de anomalías OCR, validación temprana Fail-Fast de CSVs y contrato único de HITL.
  - **[agent/](agent/README.md):** Helpers y parsing del agente curador de metadatos y su arnés con tools simuladas (`test_metadata_curator_harness.py`).
  - **[enrichers/](enrichers/README.md):** Clientes de consulta a APIs bibliográficas con payloads emulados (Crossref, OpenAlex, OpenLibrary).
  - **[errors/](errors/README.md):** Contrato de error unificado (H4): catálogo de codes, escalamiento, `error_handler`, migración de los nodos y `ErrorReview`.
  - `test_package_boundaries.py` (raíz, spec 017): `packages/clients` y `packages/transforms` se importan sin cargar LangGraph, LangChain, `packages.bulk_import`, `packages.platform` ni `apps`. Además, nada en `packages/` ni en `apps/` importa `mcps` (spec 020).
  - `test_dspace_mcp_contract.py` (raíz, spec 020): las tools del MCP de DSpace conservan sus nombres y parámetros (`tests/fixtures/dspace_mcp_tools.json`) y el formato de sus respuestas, también si DSpace no responde.
  - `test_async_blocking_calls.py` (raíz): ningún `async def` de `packages/bulk_import/` hace I/O bloqueante (MinIO, `httpx`, `requests`, `time.sleep`) fuera de un `await`, porque congelaría el event loop del worker.
  - **[platform/](platform/README.md):** Plataforma web (API FastAPI, vistas Jinja, auth, permisos, CSRF y SSE) sin base de datos ni red.

---

## 🚀 Cómo Ejecutar los Tests

```bash
# Ejecutar todas las pruebas unitarias
pytest tests/unit/ -v

# Ejecutar con reporte de cobertura sobre el paquete packages/bulk_import/
pytest tests/unit/ --cov=packages.bulk_import --cov-report=term-missing

# Ejecutar una subcarpeta específica (ej. nodos)
pytest tests/unit/nodes/ -v

# Ejecutar un archivo individual
pytest tests/unit/utils/test_text_fixers.py -v
```

---

## 📦 Dependencias y Costos

- **Dependencias de Red:** Ninguna (100% aisladas del entorno de red).
- **Contenedores Docker:** No requiere Docker ni bases de datos activas.
- **Tiempo Estimado de Ejecución:** ~3 a 6 segundos para toda la carpeta.
- **Costo en Tokens de LLM:** **$0.00** (sin consumo de API de inferencia).
