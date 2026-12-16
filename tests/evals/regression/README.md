# Regresión Semántica y Reubicación Canónica — `tests/evals/regression/`

[← Volver a tests/evals/](../README.md)

---

## 🎯 Estado y Reubicación Arquitectónica

Siguiendo la estandarización metodológica de `agent-eval-creator` (Issue #47), las pruebas originalmente ubicadas en `tests/evals/regression/` fueron consolidadas en sus ubicaciones canónicas correspondientes:

1. **Detección Determinista de Schema Drift (`test_crosswalk_drift.py`):**
   - **Nueva ubicación:** [`tests/unit/nodes/test_crosswalk_drift.py`](../../unit/nodes/test_crosswalk_drift.py)
   - **Motivo:** Evalúa funciones deterministas (`validate_config_against_csv`, `get_existing_config`) mediante mocks sin invocar modelos de lenguaje reales.

2. **Evaluación Semántica de Recuperación Reactiva (`DedupRecoveryAgent`):** eliminada junto con el agente. Los `400` del Deduplicador ahora se previenen en el `PreDedupSanitizer`, que replica la validación del backend, y los imprevistos van directo a `ErrorReview[Deduplicate]`. Los tests que lo cubren son deterministas: [`tests/unit/nodes/test_sanitizer_node.py`](../../unit/nodes/test_sanitizer_node.py), [`tests/unit/nodes/test_dedup_review.py`](../../unit/nodes/test_dedup_review.py) y los de integración de [`tests/integration/subgraphs/`](../../integration/subgraphs/README.md).

---

## 🚀 Comandos Actualizados

```bash
# 1. Ejecutar tests unitarios de detección de drift de esquemas
.venv/bin/pytest tests/unit/nodes/test_crosswalk_drift.py -v
```
