# Pruebas Unitarias de Clientes — `tests/unit/clients/`

[← Volver a tests/unit/](../README.md)

---

## 🎯 Propósito y Finalidad

El directorio `tests/unit/clients/` concentra las pruebas unitarias para los clientes de los servicios de backend, que desde la spec 018 viven en `packages/clients/`:
- `JwtRestClient` (`packages/clients/jwt_rest.py`): cliente base con autenticación JWT, renovación del token y timeouts por request.
- `CrosswalkClient` y `CrosswalkRunner` (`packages/clients/crosswalk.py`): cliente del servicio de crosswalk y ejecución de punta a punta con escritura del resultado.
- `DeduplicatorClient` (`packages/clients/deduplicator.py`): cliente del deduplicador, con polling por falta de progreso y la interpretación de sus rechazos `400` (`DataRejected`).
- `DSpaceClient` (`packages/clients/dspace.py`): sesión con CSRF y JWT, traducción de fallas y timeouts (spec 020).
- `SafImporter` (`packages/clients/dspace_import.py`): prueba en seco e importación definitiva de un lote (spec 020).
- `error_for_response` y `network_errors` (`packages/clients/http.py`): traducción de las respuestas HTTP y de los errores de red a las excepciones de negocio.
- `AiraClient` y `AiraEnricher` (`packages/clients/aira.py`): cliente del servicio de enriquecimiento, por tandas.

Los clientes reciben la URL y las credenciales como parámetros. El pipeline crea los de crosswalk y deduplicación con las fábricas de `packages/bulk_import/clients/backend.py`, que las leen del `config`.

Estas pruebas aseguran que los clientes mantengan **resiliencia de red**, gestionen adecuadamente el ciclo de vida de autenticación JWT y cumplan los contratos de interfaz con los microservicios, sin interactuar con servidores reales.

---

## 🔍 Qué se Evalúa

1. **Gestión de Autenticación y Ciclo de Vida de JWT:**
   - Adquisición inicial de token mediante credenciales de servicio.
   - Detección automática de tokens expirados o códigos HTTP 401 Unauthorized y renovación transparente (re-auth).
   - Inyección correcta de cabeceras `Authorization: Bearer <token>`.
2. **Resiliencia HTTP y Estrategia de Reintentos:**
   - Manejo de fallos transitorios de red (`ConnectTimeout`, `ReadTimeout`, `ConnectionError`).
   - Aplicación de backoff exponencial con jitter para evitar tormentas de peticiones.
   - Traducción de cada respuesta y error de red a una excepción de negocio de `packages/clients/errors.py` (`test_http_errors.py`): `401`/`403` → `AuthRejected`, estados transitorios y fallas de red → `ServiceUnavailable`, otro `4xx` → `RequestRejected`, etc.
3. **Mecanismos de Polling Asíncrono:**
   - Verificación del bucle de sondeo para tareas de deduplicación de larga duración (`check_task_status`).
   - Control de límites de tiempo de espera (`timeout`) y cancelación controlada.
4. **Reanudación de Jobs (H7):** `test_job_record.py` y `test_job_resume.py`
   - El registro en disco (`<csv de salida>.job.json`): ida y vuelta, registro ilegible y `fingerprint` de las entradas.
   - Cuántos jobs recibe un backend simulado que conserva su estado: un `503` después del envío no genera un segundo job.
   - Cuándo se descarta un job: entradas distintas, job fallido, cancelado, borrado o ajeno, y esperas abandonadas.
   - Los nodos reales con su `RetryPolicy`: tres intentos, un solo envío.
5. **Excepciones de negocio de `packages/clients` (spec 017):** `test_service_errors.py`
   - Los atributos que lee el `context` del `ErrorContract` (`service`, `http_status`, `job_id`, `detail`).
   - La marca `transient` de cada clase: solo `ServiceUnavailable` y `ServiceTimeout` se reintentan.
   - `is_transient` de `packages.clients` conserva el criterio para los errores de `requests`, `httpx`, `urllib3` y MinIO, y el grafo usa esa misma función (spec 018).
6. **AIRA (spec 019):** `test_aira_client.py` y `test_aira_enricher.py`
   - La forma exacta de cada request y la lectura de las respuestas reales de la guía de AIRA (`tests/fixtures/aira/`).
   - La traducción de fallas: `422`, `500`, `503`, sin conexión, y respuestas con campos, obras o estados inesperados.
   - El orden de búsqueda (DOI y después ISBN, nunca juntos) y que una obra no encontrada nunca devuelva datos.
   - Que lo hallado por título sea siempre una sugerencia, aunque AIRA dé `MATCHED`.
7. **DSpace (spec 020):** `test_dspace_client.py` y `test_dspace_import.py`
   - DSpace se simula a nivel de la sesión HTTP (`dspace_server.py`, también lo usan el flujo de importación y el contrato del MCP), con un guion por paso y reloj falso.
   - Un solo envío por lote aunque el worker muera en cualquier paso, y el resultado real al repetir.
   - Cada respuesta al envío da «falló» o «no se sabe», y el resultado trae el id del proceso si se conoce.
   - La espera tolera cortes breves y, junto con las descargas, termina antes del plazo del nodo.
   - Un mapfile que no se puede bajar o guardar es un aviso y no cambia el resultado.
8. **Serialización y Deserialización de Payloads:**
   - Envío de archivos en formato `multipart/form-data` (CSVs de entrada y configuraciones JSON).
   - Parseo seguro de respuestas en streaming o binarias (CSVs reconciliados devueltos por el backend).

---

## 🚀 Cómo Ejecutar los Tests

```bash
# Ejecutar la suite de clientes
pytest tests/unit/clients/ -v

# Ejecutar con salida detallada y captura de logs de reintento
pytest tests/unit/clients/ -v -s --log-cli-level=DEBUG
```

---

## 📦 Dependencias y Costos

- **Dependencias de Red:** 0 peticiones de red salientes. Toda llamada HTTP se intercepta mediante `unittest.mock` o librerías de emulación como `responses`.
- **Servicios Externos:** No requiere levantar los contenedores de backend (`deduplicator_crosswalk_web`).
- **Tiempo Estimado:** < 2 segundos.
- **Costo en Tokens:** **$0.00**.
