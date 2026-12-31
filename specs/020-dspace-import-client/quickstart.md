# Quickstart: validar la importación en DSpace

Desde la raíz del worktree, con el `.venv` activo.

## 1. Sin servicios

```bash
pytest tests/unit -m "not eval and not llm_eval"
mkdocs build --strict
grep -rnE "(from|import) mcps" packages apps   # no tiene que encontrar nada
```

Los escenarios de [spec.md](./spec.md) están en `tests/unit/clients/test_dspace_import.py` y
`tests/unit/test_dspace_import_flow.py`.

## 2. Imagen del MCP

```bash
docker compose build dspace-mcp
docker run --rm -i --network none "$(docker compose config --images dspace-mcp)" python - \
  < tests/fixtures/dump_mcp_tools.py > /tmp/mcp-tools.json
diff /tmp/mcp-tools.json tests/fixtures/dspace_mcp_tools.json
```

El `diff` no tiene que mostrar nada. Comprueba, con Python 3.11 y las dependencias de la imagen, que las
41 tools son las de antes. No se conecta a DSpace.

## 3. Con servicios: pedir permiso antes

- **Flujo hasta la aprobación:** `make test-flow`, una sola vez al terminar. Consume tokens y rechaza la
  importación definitiva.
- **Tests de integración:** `tests/integration/clients/test_hung_services.py` y
  `tests/integration/imports/`.

## 4. Importación definitiva y «Retomar» (manual, crea ítems)

Solo en el DSpace local, con una colección de prueba y permiso del usuario. Reconstruir antes la imagen
del pipeline (`docker compose -f docker-compose.platform.yml build worker-pipeline`).

1. Lanzar una importación chica desde la web y aprobarla.
2. Cuando el registro `import_launch_*.json` del run tenga `process_id`, matar el contenedor
   `worker-pipeline` y volver a levantarlo.
3. Esperar a que el run figure como `interrupted` y elegir «Retomar».

**Resultado esperado:** el run termina bien, DSpace muestra un solo proceso de importación definitiva
para el lote y la colección tiene cada ítem una sola vez.
