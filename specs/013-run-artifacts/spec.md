# Feature Specification: Descarga de artefactos de una importación

**Feature Branch**: `feature/platform-base`
**Created**: 2026-12-17
**Status**: Implementado (as-built)
**Input**: Spec retroactiva de la fase 2. Descargar desde el detalle del run los archivos que el
pipeline produce, incluso durante una pausa, para revisarlos antes de aprobar.

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Revisar antes de aprobar (Priority: P1)

Antes de aprobar la importación definitiva, el revisor descarga el CSV listo para SEDICI y la
cuarentena para controlarlos.

**Why this priority**: la aprobación final necesita evidencia descargable.

**Independent Test**: con un run en pausa en `approve_import`, el detalle lista `sedici_ready.csv` y
su descarga funciona.

**Acceptance Scenarios**:

1. **Given** un run que ya generó artefactos, **When** se abre su detalle, **Then** se listan los
   que existen con su tamaño.
2. **Given** el paquete SAF (un directorio), **When** se descarga, **Then** se entrega comprimido como
   `saf_output.zip`, generado la primera vez y regenerado solo si cambió.
3. **Given** un usuario que no puede ver el run, **When** pide un artefacto, **Then** 404.

### Edge Cases

- Un artefacto que todavía no existe: no aparece en la lista; pedirlo responde 404.
- Una clave de artefacto desconocida o una ruta con `..`: se rechaza.

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: La lista de descargables MUST ser fija: `dedup.csv`, `pending_to_review.csv`,
  `sedici_ready.csv`, `saf_output` (como zip) y `mapfile.txt`.
- **FR-002**: Todo acceso a archivos de runs MUST pasar por `ArtifactStore`.
- **FR-003**: `work/` MUST borrarse cuando el run termina `succeeded` o `cancelled`; si falla, queda
  para depurar o retomar.
- **FR-004**: La descarga MUST respetar la visibilidad del run.

### Key Entities

- **ArtifactSpec**: clave, etiqueta, nombre de archivo y si es directorio.
- **ArtifactStore**: zonas `inputs/`, `work/` y `artifacts/` de cada run.

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: Pasar a S3 cambia solo `ArtifactStore`, no a quienes lo usan.

## Assumptions

- La retención de archivos (limpieza a los 90 días, D18) queda para el roadmap.
