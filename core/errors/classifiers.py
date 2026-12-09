"""
Clasificadores por dominio: excepción → code del catálogo (camino 2 de D9).

Un clasificador recibe la excepción que agotó la `RetryPolicy` y el estado con
el que corrió el nodo, y devuelve una `Classification` o `None`. `None` significa
"no la reconozco": el `error_handler` la relanza y la ejecución falla (D7).

En H4 cada dominio clasifica a mano los casos que conoce; el clasificador
completo es H6. Los clasificadores no arman el `ErrorContract` (eso lo hace el
`error_handler` con `build_error`), así no dependen del catálogo ni del estado.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Optional

from langgraph.errors import NodeTimeoutError

from core.clients.crosswalk_client import CrosswalkApiError
from core.clients.deduplicator_client import DeduplicatorApiError
from core.errors.transient import is_transient


@dataclass(frozen=True)
class Classification:
    """Code, mensaje y `context` de una excepción reconocida."""

    code: str
    message: str
    context: dict[str, Any] = field(default_factory=dict)


Classifier = Callable[[BaseException, Mapping[str, Any]], Optional[Classification]]


def _service_attrs(exc: BaseException) -> dict[str, Any]:
    """Atributos estructurados de una excepción de cliente REST (D25), solo los que tienen valor."""
    attrs = {
        "http_status": getattr(exc, "http_status", None),
        "job_id": getattr(exc, "job_id", None),
        "detail": getattr(exc, "detail", None) or str(exc),
    }
    return {key: value for key, value in attrs.items() if value is not None}


def _is_job_timeout(exc: BaseException) -> bool:
    """Timeout de negocio: venció el `TimeoutPolicy` del nodo o el polling del job (`timed_out`)."""
    return isinstance(exc, NodeTimeoutError) or bool(getattr(exc, "timed_out", False))


_REJECTED_FILE = re.compile(r"csv_file([12])")
_REJECTED_ROW = re.compile(r"\(fila (\d+)\)")
_REJECTED_FIELD = re.compile(r"campo obligatorio '([^']+)'")
_REJECTED_COLUMNS = re.compile(r"faltan las columnas obligatorias \[([^\]]*)\]")
_HEADERS_REJECTED = "Faltan metadatos obligatorios"
# Mensaje del cliente cuando faltan las credenciales en `.env` (no hay respuesta HTTP)
_MISSING_CREDENTIALS = "Credenciales no configuradas"


def parse_dedup_rejection(detail: Optional[str]) -> dict[str, Any]:
    """
    Datos de un `400` del Deduplicador: el mensaje del backend y, si los nombra,
    el archivo (`csv_file1`/`csv_file2`), la fila de datos y el campo.

    El backend responde `{"error": "<mensaje>"}`; si el texto no es JSON se usa tal cual.
    """
    if not detail:
        return {}
    message = detail
    try:
        parsed = json.loads(detail)
        if isinstance(parsed, dict) and isinstance(parsed.get("error"), str):
            message = parsed["error"]
    except (ValueError, TypeError):
        pass

    info: dict[str, Any] = {"backend_message": message}
    if match := _REJECTED_FILE.search(message):
        info["file"] = f"csv_file{match.group(1)}"
    if match := _REJECTED_ROW.search(message):
        info["row"] = int(match.group(1))
    if match := _REJECTED_FIELD.search(message):
        info["field"] = match.group(1)
    elif match := _REJECTED_COLUMNS.search(message):
        info["field"] = match.group(1).replace("'", "").strip()
    return info


def classify_deduplicate(exc: BaseException, state: Mapping[str, Any]) -> Optional[Classification]:
    """
    `Deduplicate`:
      - vence el `TimeoutPolicy` del nodo o el polling del job → `DEDUP_JOB_TIMEOUT`;
      - error de red o de sobrecarga → `DEDUP_SERVICE_UNAVAILABLE`;
      - `400` sobre un CSV → `DEDUP_DATA_REJECTED` (revisión humana con la fila señalada);
      - `400` sobre los parámetros del pedido → `DEDUP_REQUEST_INVALID` (bug del cliente);
      - `401`/`403` o credenciales ausentes → `DEDUP_AUTH_REJECTED`;
      - cualquier otro `DeduplicatorApiError` (`500`, `404`, job `FAILED` o `CANCELLED`,
        respuesta sin id de job) → `DEDUP_JOB_FAILED` (revisión: reintentar más tarde).
    """
    context = {"output_path": state.get("dedup_output_csv_path"), **_service_attrs(exc)}
    if _is_job_timeout(exc):
        return Classification("DEDUP_JOB_TIMEOUT", f"La deduplicación superó el tiempo máximo de espera: {exc}", context)
    if is_transient(exc):
        return Classification("DEDUP_SERVICE_UNAVAILABLE", f"El deduplicador no responde: {exc}", context)
    if not isinstance(exc, DeduplicatorApiError):
        return None

    status = getattr(exc, "http_status", None)
    if status == 400:
        rejection = parse_dedup_rejection(getattr(exc, "detail", None))
        message = rejection.get("backend_message", str(exc))
        if "file" in rejection or message.startswith(_HEADERS_REJECTED):
            return Classification(
                "DEDUP_DATA_REJECTED", f"El deduplicador rechazó un CSV: {message}", {**context, **rejection},
            )
        return Classification(
            "DEDUP_REQUEST_INVALID", f"El deduplicador rechazó los parámetros del pedido: {message}",
            {**context, **rejection},
        )
    if status in (401, 403) or str(exc).startswith(_MISSING_CREDENTIALS):
        return Classification(
            "DEDUP_AUTH_REJECTED", f"El deduplicador rechazó las credenciales: {exc}", context,
        )
    return Classification("DEDUP_JOB_FAILED", f"El job de deduplicación falló en el servidor: {exc}", context)


def crosswalk_classifier(input_key: str, config_key: str) -> Classifier:
    """
    Clasificador de un nodo de crosswalk que lee `state[input_key]` con el config `state[config_key]`:
      - vence el `TimeoutPolicy` del nodo o el polling del job → `CROSSWALK_JOB_TIMEOUT`;
      - error de red o de sobrecarga → `CROSSWALK_SERVICE_UNAVAILABLE`;
      - cualquier otro `CrosswalkApiError` → `CROSSWALK_JOB_FAILED`.
    """
    def classify(exc: BaseException, state: Mapping[str, Any]) -> Optional[Classification]:
        context = {
            "input_path": state.get(input_key, ""),
            "config_path": state.get(config_key, ""),
            **_service_attrs(exc),
        }
        if _is_job_timeout(exc):
            return Classification("CROSSWALK_JOB_TIMEOUT", f"El crosswalk superó el tiempo máximo de espera: {exc}", context)
        if is_transient(exc):
            return Classification("CROSSWALK_SERVICE_UNAVAILABLE", f"El servicio de crosswalk no responde: {exc}", context)
        if isinstance(exc, CrosswalkApiError):
            return Classification("CROSSWALK_JOB_FAILED", f"El crosswalk falló: {exc}", context)
        return None

    return classify


def dspace_timeout_classifier(code: str, message: str) -> Classifier:
    """
    Clasificador de un nodo de DSpace (`ValidateDspaceTarget`, `DryRunImport`, `ImportToDspace`).

    Esos nodos reportan sus errores de dominio ellos mismos (camino 1 de D9).
    Solo clasifican el vencimiento de su `TimeoutPolicy`: la excepción se lanza
    fuera del nodo y el nodo no la puede capturar. Cualquier otra excepción que
    se les escape no se reconoce y la ejecución falla (D7).

    Args:
        code:    code del catálogo para el timeout.
        message: texto del error; se le agrega el detalle del timeout.
    """
    def classify(exc: BaseException, state: Mapping[str, Any]) -> Optional[Classification]:
        if not isinstance(exc, NodeTimeoutError):
            return None
        context = {"collection": state.get("dspace_collection") or "", "detail": str(exc)}
        return Classification(code, f"{message} ({exc})", context)

    return classify
