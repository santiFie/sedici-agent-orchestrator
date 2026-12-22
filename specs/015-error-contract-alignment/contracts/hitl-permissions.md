# Contrato: permisos de los HITL (cambios de la 015)

Reemplaza la tabla de [docs/platform/hitl.md §1](../../../docs/platform/hitl.md).

| `kind` | Nodo(s) | Permiso |
|---|---|---|
| `validate_regex` | `SeparatorRegexReview` | `hitl:validate_regex` |
| `error_review` | `ErrorReview[<nodo>]` para los nodos con `review=True` en `core/errors/profiles.py`: PDFIngest, GenerateSourceCrosswalkConfig, FinalizeSourceCrosswalkConfig, MapSourceToGeneric, MapSediciToGeneric, Deduplicate, MapToSediciFormat, ValidateDspaceTarget, DryRunImport | `hitl:error_review` |
| `approve_import` | `ApproveImport` | `hitl:approve_import` |

- Un kind sin mapear queda reservado a `admin:roles.manage` y se registra un warning. Es el
  comportamiento de la 011, sin cambios.
- La autorización para resolver usa `approval_requests.required_permission`, que se fija al crear
  la solicitud, igual que en la 011.
- Roles de sistema: `catalogador` y `revisor` reciben los tres `hitl:*`; `admin`, todo el catálogo.
- Retirados: `hitl:dedup_review` y `hitl:dspace_target`. Los kinds `dedup_error_review` y
  `dspace_target_review` ya no los genera el pipeline.
