# Architecture Decision Records (ADR)

Cada ADR registra una decisión de arquitectura: el contexto, la decisión, las alternativas descartadas y las consecuencias. No se editan una vez aceptados. Si una decisión cambia, se escribe un ADR nuevo que reemplaza al anterior.

| # | Decisión | Estado |
|---|---|---|
| [0001](0001-monorepo-incremental.md) | Evolucionar este repo a monorepo de forma incremental | Aceptado |
| [0002](0002-jinja-htmx.md) | Frontend server-side con Jinja + HTMX (islas React solo si hacen falta) | Aceptado |
| [0003](0003-procrastinate.md) | Procrastinate (cola sobre PostgreSQL) para el worker | Aceptado |
| [0004](0004-sesiones-postgres.md) | Login local con sesiones opacas en PostgreSQL y RBAC por permisos | Aceptado |
| [0005](0005-pipeline-en-worker.md) | El pipeline corre en proceso en un worker propio, con pausas HITL por jobs | Aceptado |

Plantilla: copiar un ADR existente y mantener las secciones *Contexto*, *Decisión*, *Alternativas consideradas* y *Consecuencias*.
