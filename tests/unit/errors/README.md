# Tests del contrato de error (H4)

Tests unitarios del manejo de errores unificado con `ErrorContract` (`core/errors/`). No requieren Docker ni LLM. El diseño y las decisiones están en `docs/manejo_errores/plan_implementacion_h4.md`.

- **Contrato y catálogo (`test_error_contract.py`):** el catálogo central de codes y las intenciones de sus opciones, que todo code emitido por el código esté en el catálogo (y viceversa), las etiquetas de LangSmith (D17), `build_error` con el `context` tipado y saneado, `add_context` y `escalate` (escalamiento monótono), `report`, `clear_error` y el reducer de `node_errors`, que un `ErrorContract` sobrevive al checkpointer, y los atributos estructurados de las excepciones de los clientes.
- **Escalamiento (`test_escalation.py`):** `is_transient`, los clasificadores por dominio, el registro de perfiles de nodo (cobertura de todos los nodos de los subgrafos), `resolve_intent`, el router de escalamiento y el `error_handler` de LangGraph en grafos compilados: transitorio resuelto y agotado, CSV rechazado y job fallido hacia la revisión, credenciales rechazadas como fatal, error sin revisión e inesperado. El mecanismo genérico de agente (N1) se prueba con un perfil de prueba.
- **Migración de nodos (`test_node_migration.py`):** la validación del config de crosswalk que antes se ignoraba, que una finalización corta cada subgrafo (PDFs, lote vacío, config inválido, SAF) y que el modo paso a paso combina `node_errors` como el reducer.
- **Escalamiento con el grafo compilado (`test_escalation_graph.py`, D19):** los caminos de §6 sobre el `CrosswalkDedupSubgraph` real dentro de un grafo padre con `FinalizePipeline`: transitorio resuelto y agotado ("reintentar más tarde"), CSV rechazado resuelto con un CSV manual, CSV manual inválido al que se le vuelve a preguntar (B4/B5), job cancelado con "reintentar más tarde", credenciales rechazadas como fatal, error sin resolver que se cierra con su code, excepción inesperada que se propaga y revisión que atiende solo su propio error.
- **Mitigación del bug de ids de LangGraph (`test_handler_keep_alive.py`):** el `error_handler` mantiene viva, sin traceback, cada excepción que traduce, para que un `GraphInterrupt` posterior no reutilice su id y pierda la pausa de la revisión (§10.4 del informe de errores del Deduplicador); una excepción sin clasificar se relanza intacta y la cola está acotada.
- **Cableado (`test_wiring.py`):** cada nodo de los subgrafos compilados tiene la `RetryPolicy` de su perfil y lleva `error_handler` solo si es una hoja que clasifica (D27); `ImportToDspace` nunca se reintenta solo.
- **Revisión humana (`test_review.py`):** `ErrorReview[<nodo>]`: opciones del catálogo, intención → destino (`retry_later`, `abort`, volver a validar el destino), escalamiento al entrar, errores de cableado y el presentador por defecto.

```bash
pytest tests/unit/errors -v
```
