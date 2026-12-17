# Feature Specification: Lanzar una importación masiva desde la web

**Feature Branch**: `feature/platform-base`
**Created**: 2026-12-17
**Status**: Implementado (as-built)
**Input**: Spec retroactiva de la fase 2. Formulario para lanzar una importación a SEDICI subiendo
los CSV (o indicando un bucket de MinIO) y eligiendo la colección destino, con validación de los
archivos antes de encolar.

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Importar desde un CSV (Priority: P1)

Un catalogador sube el CSV de origen y el CSV exportado de SEDICI, elige la colección y lanza la
importación.

**Why this priority**: es el caso de uso principal de la plataforma.

**Independent Test**: completar `/imports/new` con dos CSV válidos crea un run `queued` y redirige
a su detalle.

**Acceptance Scenarios**:

1. **Given** un usuario con `workflow:bulk_import.run`, **When** envía el formulario con archivos
   válidos, **Then** los archivos se guardan en `inputs/` del run, se crea el run y se encola
   `bulk_import_start`.
2. **Given** un CSV sin columna de título ni DOI, **When** se envía, **Then** el formulario muestra el
   error y no se crea ningún run.
3. **Given** un usuario sin el permiso, **When** abre `/imports/new`, **Then** recibe 403.

---

### User Story 2 - Importar PDFs desde MinIO (Priority: P2)

El catalogador elige la fuente "PDFs en MinIO", indica el bucket (y un prefijo opcional) y lanza
la importación.

**Why this priority**: segunda fuente soportada por el pipeline.

**Independent Test**: con `input_source_type = pdf_minio` y sin bucket, el formulario lo rechaza.

**Acceptance Scenarios**:

1. **Given** la fuente `pdf_minio`, **When** falta el bucket, **Then** se informa el error.
2. **Given** la fuente `csv`, **When** falta el CSV de origen, **Then** se informa el error.

### Edge Cases

- Archivo mayor a `APP_MAX_UPLOAD_MB` (200): se corta la subida con un error claro.
- Umbral seguro mayor que el de revisión: se rechaza.
- Archivo no UTF-8 o sin filas: se rechaza con el mismo criterio que el nodo `ValidateInputCSVs`.

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: El formulario MUST pedir `source_name` (letras, números, `-`, `_`),
  `dspace_collection` (UUID), `input_source_type` (`csv` o `pdf_minio`), el CSV exportado de
  SEDICI (obligatorio en cada run), enriquecimiento sí/no, umbrales (defaults 10 y 30) y si se
  importan bitstreams (por defecto no).
- **FR-002**: Los CSV MUST validarse antes de encolar con las mismas reglas que el nodo
  `ValidateInputCSVs` (`packages/csv_rules`).
- **FR-003**: Las subidas MUST escribirse por streaming con un límite configurable.
- **FR-004**: `run.input` MUST guardar parámetros y nombres de archivo, no rutas absolutas.
- **FR-005**: El sistema MUST exponer `POST /api/imports` (multipart) y `/imports/new`.
- **FR-006**: El lanzamiento MUST auditarse (`imports.launched`).
- **FR-007**: El worker MUST armar el estado inicial del grafo (`build_graph_input`) con
  `workspace_dir` en `work/` y las rutas de artefactos en `artifacts/`.

### Key Entities

- **ImportParams**: parámetros validados del lote.
- **Run (kind `bulk_import`)**: run con su carpeta `/data/runs/{id}/` (`inputs/`, `work/`,
  `artifacts/`).

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: Un CSV inválido se rechaza en el formulario, sin crear run ni ocupar el worker.
- **SC-002**: Las reglas de columnas son las mismas en la api y en el pipeline (una sola fuente).

## Assumptions

- La colección se elige por UUID; un selector de colecciones queda para el roadmap.
