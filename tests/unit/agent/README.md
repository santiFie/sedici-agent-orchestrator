# Pruebas Unitarias del Agente Curador de Metadatos — `tests/unit/agent/`

[← Volver a tests/unit/](../README.md)

---

## 🎯 Propósito y Finalidad

El directorio `tests/unit/agent/` contiene las pruebas unitarias del `MetadataCuratorAgent` (`core/agent/metadata_curator_agent.py`), el agente que propone correcciones de metadatos durante la curación.

> [!NOTE]
> Hasta diciembre de 2026 este directorio también contenía los tests del agente de recuperación de la deduplicación (`DedupRecoveryNode`) y de su memoria episódica. El agente se eliminó: los `400` del Deduplicador se previenen de forma determinista en el `PreDedupSanitizer` (ver [`tests/unit/nodes/`](../nodes/README.md)) y los que no se pueden prever van directo a `ErrorReview[Deduplicate]`. El análisis está en `docs/manejo_errores/analisis_errores_deduplicador_csv_reales.md`.

---

## 🔍 Qué se Evalúa

### 1. Helpers y parsing (`test_metadata_curator_agent.py`)
- **Construcción del mensaje:** `construir_mensaje_curacion` serializa las filas como un bloque JSON válido, incluye los campos de curación y excluye los vacíos.
- **Parsing tolerante:** `parsear_respuesta_agente` acepta un bloque Markdown con JSON, JSON directo o un objeto único, y devuelve una lista vacía ante respuestas vacías o no parseables.

### 2. Arnés con tools simuladas (`test_metadata_curator_harness.py`)
- Corre el grafo del agente con tools simuladas sobre `tests/data/ingest/curation/curation_dataset.json`: invocación, enrutamiento a las tools y consolidación de las correcciones.
- Está marcado como `eval`: usa un LLM real y no corre con el filtro `-m "not eval and not llm_eval"`.

---

## 🚀 Cómo Ejecutar los Tests

```bash
# Helpers y parsing (sin LLM)
pytest tests/unit/agent/test_metadata_curator_agent.py -v

# Arnés con LLM real (consume tokens)
pytest tests/unit/agent/test_metadata_curator_harness.py -m eval -v
```

---

## 📦 Dependencias y Costos

- **`test_metadata_curator_agent.py`:** sin red, menos de 1 segundo, **$0.00**.
- **`test_metadata_curator_harness.py`:** requiere las API keys de los proveedores de LLM y consume tokens.
