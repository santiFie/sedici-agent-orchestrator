# Quickstart: validar la 015

Guía para comprobar la spec de punta a punta. El detalle de los payloads está en
[contracts/run-events.md](contracts/run-events.md) y en [data-model.md](data-model.md).

## 1. Tests unitarios (sin Docker, sin LLM)

```bash
source .venv/bin/activate
pytest tests/unit -m "not eval and not llm_eval"
```

**Se espera:**

- Todo en verde.
- Ningún `xfail` de `tests/unit/platform/`. Los dos de OpenAlex no son de la plataforma.
- `test_every_hitl_kind_in_core_has_a_permission` pasa.

```bash
pytest tests/unit/platform/test_hitl_forms.py tests/unit/platform/test_pipeline_events.py \
       tests/unit/platform/test_permissions.py tests/unit/platform/test_image_boundary.py -v
```

## 2. Documentación

```bash
mkdocs build --strict
```

## 3. Migración (requiere la base de `docker-compose.platform.yml`; solo si el usuario lo pide)

```bash
alembic upgrade head      # aplica 0006
alembic downgrade -1      # vuelve a 0005: reaparecen hitl:dedup_review y hitl:dspace_target
alembic upgrade head
```

**Se espera:**

- Después del upgrade, en `app.permissions` no están los dos permisos viejos y está
  `hitl:error_review`.
- `catalogador` y `revisor` lo tienen.
- Si había un run en `waiting_approval` con una solicitud `dedup_error_review` pendiente, ahora
  está `failed` (no retomable), la solicitud está `cancelled` y hay un `imports.closed_by_migration`
  en la auditoría.

## 4. Run real (criterio de cierre de la F2; requiere `make up` y la plataforma)

1. Con un usuario `catalogador`, lanzar una importación que provoque una revisión de error. Dos
   formas:
   - una colección destino con un UUID válido que no exista en DSpace
     (`DSPACE_COLLECTION_NOT_FOUND`);
   - apagar el deduplicador después de iniciar el run (`DEDUP_SERVICE_UNAVAILABLE` después de
     los reintentos).
2. Ver en la bitácora del run:
   - el `progress` del nodo con su code, categoría y mensaje legibles;
   - los eventos `recovery` (p. ej. «Deduplicate · Reintento automático · escaló (DEDUP_SERVICE_UNAVAILABLE)», «Operador» después de
     decidir).
3. Abrir la Bandeja con ese mismo usuario: la solicitud `error_review` aparece y se puede resolver.
4. Corregir la causa y elegir «Reintentar» (o «Cambiar la colección»). El run sigue, y la
   bitácora muestra «<nodo> · Operador · reintentó (<code>)» y, cuando el nodo termina bien, «<nodo> · Operador · resuelto (<code>)»
   con el tiempo de recuperación.
5. Con una fuente `pdf_minio` que tenga PDFs ilegibles: la bitácora muestra **un** evento por
   resultado (p. ej. «PDFIngest · Reintento automático · 12 a cuarentena (PDF_EXTRACTION_FAILED)»), no uno por PDF.

## 5. Variables de entorno

```bash
grep -E "EPISODIC_MEMORY_DIR|HF_TOKEN|HF_HOME" .env.pipeline.example docker-compose.platform.yml   # sin resultados
grep -E "^(# )?(PDF_INGEST|CURATION|ENRICHMENT)_MAX_CONCURRENCY|MINIO_(CONNECT|READ)_TIMEOUT|MINIO_MAX_RETRIES|SSL_CERT_FILE" .env.pipeline.example
grep -E "^METADATA_EXTRACTOR_(API|MCP)_URL=.+" .env.pipeline.example
```
