# Data Model: Transformaciones locales

No hay tablas ni campos nuevos en el `State`.

## CSV listo para SEDICI

| Elemento | Regla |
|---|---|
| Codificación | UTF-8, con o sin BOM |
| Encabezado de metadato | `esquema.elemento[.calificador]`, con idioma opcional: `[es]` o separado por un espacio |
| `files` | Opcional. Rutas de adjuntos separadas por `\|\|` |
| Columnas sin nombre o `Unnamed:` | Se descartan |
| Columnas sin elemento | Sin punto (`id`) o sin texto después (`dc.`). Se omiten, con un `WARNING` por generación que las nombra |
| Celda | Texto literal. Vacía significa ausente. Varios valores se separan con `\|\|` |
| Filas | Una por ítem, al menos una. Las líneas en blanco no cuentan. Las celdas que faltan al final son vacías; una fila con celdas de más es un error |

## Paquete SAF

```text
saf_output/
└── item_NNN/                 # tres dígitos como mínimo, en el orden del CSV
    ├── dublin_core.xml       # esquema dc
    ├── metadata_<esquema>.xml
    ├── contents              # un nombre de adjunto por línea; vacío si no hay
    └── <adjuntos>
```

- Todos los ítems tienen un XML por cada esquema del encabezado, aunque quede sin valores, como hoy.
- Los valores se escriben sin espacios al principio ni al final. Los que quedan vacíos se omiten.
- Los nombres de adjuntos son únicos en el ítem y no coinciden con los archivos del paquete.

## Estados del destino

| Antes | Generación correcta | Generación fallida |
|---|---|---|
| No existe | Paquete nuevo | No existe |
| Vacío o solo `item_NNN` | Paquete nuevo, sin restos | Queda como estaba |
| Con otro contenido | — | Error, sin borrar nada |

## Error

`SafGenerationError`: mensaje en español, con el ítem y el archivo si corresponde. El grafo lo traduce a
`SAF_GENERATION_FAILED`, con `csv_path`, `saf_path` y `detail` en el `context`.
