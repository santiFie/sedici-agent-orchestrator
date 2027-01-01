# Fixtures y Mocks Compartidos — `tests/fixtures/`

[← Volver a tests/](../README.md)

---

## 🎯 Propósito y Finalidad

El directorio `tests/fixtures/` centraliza los generadores de datos sintéticos, módulos de emulación compartidos, grabaciones de red (VCR/cassettes) y definiciones globales de fixtures para la suite de pruebas de Pytest.

Su propósito arquitectónico es:
1. **Evitar la Duplicación de Código:** Proveer helpers estandarizados para generar estructuras complejas (estados de LangGraph, respuestas multipart de microservicios, paquetes SAF simulados) accesibles desde cualquier nivel de la suite.
2. **Garantizar el Aislamiento:** Gestionar el ciclo de vida de creación y destrucción de recursos efímeros (`teardown`), previniendo colisiones en el sistema de archivos cuando los tests se ejecutan en paralelo o en entornos de CI.
3. **Reproducibilidad:** Ofrecer grabaciones estáticas de respuestas de APIs externas para asegurar que los cambios en servicios de terceros no rompan las pruebas sin previo aviso.

---

## 🔍 Qué Proporciona este Módulo

1. **Generadores Sintéticos de Datos Tabulares:**
   - Creación bajo demanda de archivos CSV con delimitadores arbitrarios, encodings dispares y combinaciones específicas de columnas (faltantes, corruptas, válidas).
   - Simulación de lotes de metadatos de gran volumen para pruebas de estrés y rendimiento.
2. **Mocks de Clientes de Servicios:**
   - Emulación de `CrosswalkClient`: Respuestas prefabricadas de transformaciones exitosas, errores de parseo de sintaxis JSON y caídas con códigos HTTP 500.
   - Emulación de `DeduplicatorClient`: Respuestas inmediatas o demoradas de tareas de deduplicación con matrices de similitud sintéticas.
3. **Estados Sintéticos de LangGraph (`State`):**
   - Diccionarios base con valores por defecto validados según la definición tipada en `packages/bulk_import/state.py`.
   - Modificadores fluidos para inyectar errores controlados en campos como `node_errors`, `input_source_type` o `dspace_collection`.
4. **Respuestas reales de AIRA (`aira/`):**
   - Solicitudes y respuestas de `/enrich` y `/resolve`, copiadas de la guía para clientes de AIRA: una por cada estado posible, y un `422`.
   - `fake_aira.py`: AIRA simulada sobre `httpx.MockTransport`. Valida la entrada como el servicio y permite programar fallas.
5. **Referencia del SAF (`saf_reference/`, spec 021):**
   - `input.csv` y `expected/`: un CSV en formato SEDICI y el paquete que generaba el código anterior (`dspace-csv-archive`).
   - `real_packages.json`: el hash de cada archivo que ese código generaba para tres CSV reales de `tests/data/`. `real_csvs.py` indica cuáles son y qué columnas se quitan de cada uno.
6. **Referencia de los correctores (`metadata_corrections/`, spec 021):** un CSV y lo que entregaban el corrector genérico y el de SCOPUS.

Las dos referencias se generaron el 2027-01-01 con el código anterior, que ya no está en el repo. **No se regeneran:** hacerlo con el código actual las deja sin nada que comprobar.

---

## 🚀 Cómo se Utilizan las Fixtures

Las fixtures declaradas en este módulo y en los archivos `conftest.py` son descubiertas y resueltas automáticamente por Pytest:

```python
# Ejemplo de consumo en un test:
def test_mi_nodo(base_state, make_csv, mock_crosswalk_client):
    csv_path = make_csv("datos.csv", [{"id": "1", "title": "Paper A"}])
    base_state["source_csv_path"] = csv_path
    
    # Ejecución con mocks listos...
```

---

## 📦 Dependencias y Costos

- **Dependencias de Red:** 0 (totalmente local).
- **Consumo de Memoria:** Efímero, liberado al finalizar cada sesión de prueba.
- **Costo en Tokens:** **$0.00**.
