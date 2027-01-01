# Contrato: `packages/transforms`

Funciones síncronas y sin red. No importan el grafo ni la plataforma.

## `packages.transforms.saf`

`write_saf(csv_path: str, output_dir: str) -> int`

Genera el paquete en `output_dir` y devuelve la cantidad de ítems. Crea las carpetas que falten. Los adjuntos
se buscan en la carpeta que contiene a `output_dir`.

| Lo que pasa | Resultado |
|---|---|
| El CSV no existe, no es UTF-8 o tiene una fila con celdas de más | `SafGenerationError` |
| El CSV no tiene filas | `SafGenerationError`. El lote sin ítems nuevos no llega hasta acá: termina antes con `empty_batch` |
| Un adjunto no existe, no es un archivo o está fuera de la carpeta | `SafGenerationError` con el ítem y el adjunto |
| El destino tiene contenido que no es de un SAF | `SafGenerationError`, sin borrar nada |
| Error de disco | `SafGenerationError`, con el error original como causa |
| Una fila tiene menos celdas que el encabezado | Las que faltan cuentan como vacías |
| Una columna no tiene elemento (`id`, `collection`) | Se omite; un `WARNING` con sus nombres |
| Carácter que XML no admite | Se quita; `WARNING` con el ítem y el campo |
| Cualquier otra excepción | Escapa sin traducir |

## `packages.transforms.separators`

La interfaz de hoy, sin cambios: `apply_separator`, `occurs`, `splits`, `data_symbols`, `multi_value_score`,
`strong_values`, `has_doubt`, `rank_samples`, `candidate_literals`, `evaluate_separator`, `truncate_text`,
`visible_tokens`, `before_after`, `format_diagnosis`, las clases `SeparatorIssue` y `SeparatorEvaluation`, y las
constantes `JOINER`, `NO_SEPARATOR` y `LITERAL_CANDIDATES`.

La ruta anterior, `packages.bulk_import.nodes.source_to_generic.separators`, deja de existir.

## `packages.transforms.metadata_corrections`

La interfaz de hoy: `get_corrector(source_name)`, `MetadataCorrector.correct(df)` y `ScopusCorrector`. El
DataFrame MUST traer texto y usar `""` para los valores ausentes. La ruta anterior,
`packages.bulk_import.scripts.metadata_corrections`, deja de existir.

## `packages.transforms.errors`

- `SafGenerationError(Exception)`. Code: `SAF_GENERATION_FAILED`.
- `CsvReadError(Exception)`, con `path`. Code: `CSV_UNREADABLE`. `write_saf` la convierte en `SafGenerationError`.

## `packages.transforms.csv_text`

`read_csv_text(path) -> (encabezado, filas)`: todo como texto, filas cortas completadas con `""` y sin líneas en
blanco. Lanza `CsvReadError` si el archivo falta, está vacío, no es UTF-8 o tiene una fila con celdas de más.
