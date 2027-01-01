# Transformaciones locales — `tests/unit/transforms/`

[← Volver a tests/unit/](../README.md)

Tests de `packages/transforms/` (spec 021). No necesitan servicios, LLM ni el grafo.

| Archivo | Qué verifica |
|:---|:---|
| `test_saf.py` | `write_saf`: el paquete SAF tiene los valores del CSV, sin cambios, y las fallas previstas dan `SafGenerationError` |
| `test_csv_text.py` | `read_csv_text`: la lectura que comparten el SAF y las correcciones |
| `test_separators.py` | Separadores de autores y temas: misma semántica que el motor (`re.sub`), filas con varios autores primero y tres señales de la heurística |

Los correctores de metadatos se prueban a través de su nodo, en `tests/unit/nodes/test_correction_node.py`.

## Generador de SAF

- **Referencia byte a byte:** un CSV sintético y tres CSV reales generan el mismo paquete que el código
  anterior a la spec 021. Ver [Fixtures](../../fixtures/README.md). Si falla, se corrige el generador: la
  referencia no se regenera.
- **Export real de 500 ítems:** cada valor del CSV está en su esquema, elemento, calificador e idioma, y no
  hay valores de más.
- **Un test por defecto corregido:** números y textos alterados, caracteres que XML no admite, restos de una
  generación anterior, adjuntos que se pisan y campos en el esquema equivocado.
- **Fallas:** el mensaje nombra el ítem y el archivo, no queda un paquete a medias, no se borra contenido
  ajeno y un error inesperado escapa sin traducir.

```bash
pytest tests/unit/transforms -v
```
