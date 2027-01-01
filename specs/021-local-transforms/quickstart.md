# Quickstart: validar la spec 021

Desde la raíz del repo, con el `.venv` activo. Los pasos 1 a 3 no necesitan servicios.

## 1. Tests de la spec

```bash
pytest tests/unit/transforms tests/unit/nodes/test_saf_node.py tests/unit/nodes/test_correction_node.py \
  tests/unit/errors tests/unit/test_package_boundaries.py
```

Esperado: todo en verde, incluida la comparación con el paquete de referencia.

## 2. Un caso a mano

```bash
DIR=$(mktemp -d)
printf 'dc.title[es],dc.date.issued,sedici.identifier.issn\nA,2024,01234567\nNA,,00123456\n' > "$DIR/in.csv"
python -c "import sys; from packages.transforms.saf import write_saf; print(write_saf(sys.argv[1], sys.argv[2]))" \
  "$DIR/in.csv" "$DIR/saf"
cat "$DIR"/saf/item_00*/*.xml
```

Esperado: `2`, el año `2024`, los ISSN con sus ceros y el título `NA`. El segundo ítem no tiene fecha.

## 3. Suite completa y documentación

```bash
pytest tests/unit -m "not eval and not llm_eval"
mkdocs build --strict
```

Referencia antes del cambio: 1741 tests en verde (2027-01-01).

## 4. Flujo real (avisar antes al usuario)

```bash
make test-flow
```

Necesita los servicios levantados y usa LLM reales. Se corre una vez, al terminar. El test rechaza la
aprobación, así que no importa nada en DSpace.
