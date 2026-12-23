"""
Façade de re-exportaciones del pipeline de importación a SEDICI.

Este módulo centraliza todas las re-exportaciones de los nodos del pipeline
para mantener compatibilidad con:
  - Los tests que importan directamente desde `packages.bulk_import.nodes.pipeline_nodes`.
  - El archivo `packages/bulk_import/graph.py` que re-exporta hacia `packages.bulk_import.graph`.
  - Scripts externos que dependen de este módulo.

El código de implementación de cada nodo vive en módulos separados:
  - packages/bulk_import/nodes/setup_node.py         → setup_workspace
  - packages/bulk_import/nodes/crosswalk_nodes.py    → map_source_to_generic, map_sedici_to_generic,
                                       map_to_sedici_format, _run_crosswalk, _save_csv
  - packages/bulk_import/nodes/dedup_node.py         → deduplicate
  - packages/bulk_import/nodes/reconciliation_node.py → metadata_reconciliation,
                                        _load_crosswalk_mappings, _resolve_source_id_column
  - packages/bulk_import/nodes/correction_node.py    → metadata_corrections
  - packages/bulk_import/nodes/saf_node.py           → generate_saf_to_import
  - packages/bulk_import/nodes/import_node.py        → import_to_dspace

Para extender o modificar un nodo, editar el módulo correspondiente,
NO este archivo.
"""

# ---------------------------------------------------------------------------
# Re-exportaciones — mantienen la interfaz pública del módulo original
# ---------------------------------------------------------------------------

from packages.bulk_import.nodes.setup_node import (  # noqa: F401
    setup_workspace,
)

from packages.bulk_import.nodes.crosswalk_nodes import (  # noqa: F401
    map_source_to_generic,
    map_sedici_to_generic,
    map_to_sedici_format,
    _run_crosswalk,
    _save_csv,
)

from packages.bulk_import.nodes.dedup_node import (  # noqa: F401
    deduplicate,
)

from packages.bulk_import.nodes.reconciliation_node import (  # noqa: F401
    metadata_reconciliation,
    _load_crosswalk_mappings,
    _resolve_source_id_column,
)

from packages.bulk_import.nodes.correction_node import (  # noqa: F401
    metadata_corrections,
)

from packages.bulk_import.nodes.saf_node import (  # noqa: F401
    generate_saf_to_import,
)

from packages.bulk_import.nodes.import_node import (  # noqa: F401
    import_to_dspace,
)


# ---------------------------------------------------------------------------
# Stub para compatibilidad con paso pendiente de implementación
# ---------------------------------------------------------------------------

def get_pdfs(state: dict) -> None:
    """Paso 7 — Obtención de los PDFs. (Pendiente de implementación)"""
    pass
