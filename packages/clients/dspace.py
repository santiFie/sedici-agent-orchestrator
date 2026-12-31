"""
Cliente de la API REST de DSpace 7+ (spec 020).

Lo usan el pipeline (a través de `SafImporter`, `packages/clients/dspace_import.py`) y el servidor
MCP de DSpace. Es síncrono, sobre `requests`: quien lo use desde código async lo corre en un hilo.

La sesión mantiene:
  - la cookie CSRF (`DSPACE-XSRF-COOKIE`), que las escrituras devuelven en `X-XSRF-TOKEN`;
  - el JWT del login en `Authorization`. Ante un 401 se renueva y el pedido se repite una vez: un
    401 garantiza que DSpace no lo procesó.

Flujo de autenticación:
  1. GET  /api/authn/status → DSpace entrega el token CSRF.
  2. POST /api/authn/login  → credenciales + CSRF; el JWT vuelve en `Authorization`.

Ninguna falla sale como error de `requests`: `packages/clients/http.py` la traduce a la jerarquía de
`packages.clients.errors`. Todo pedido tiene timeout: sin él, un DSpace colgado bloquea el hilo para
siempre (H5).
"""

from __future__ import annotations

import json as jsonlib
import logging
from typing import Any, Optional

import requests

from packages.clients.errors import AuthRejected, ProtocolMismatch, ResourceNotFound, ServiceNotConfigured
from packages.clients.http import error_for_response, network_errors

logger = logging.getLogger(__name__)

SERVICE = "dspace"
_LABEL = "DSpace"

Timeout = tuple[float, float]

# (conexión, lectura) en segundos. La conexión tiene que fallar rápido; la lectura deja margen para
# los pedidos lentos, como el lanzamiento de un script con un archivo.
DEFAULT_TIMEOUT: Timeout = (5.0, 60.0)

_CSRF_COOKIE = "DSPACE-XSRF-COOKIE"
_CSRF_HEADER = "X-XSRF-TOKEN"


class DSpaceClient:
    """Cliente autenticado de DSpace. No hace ningún pedido al crearse."""

    def __init__(self, base_url: str, email: str, password: str) -> None:
        self.base_url = (base_url or "").rstrip("/")
        self.email = email
        self.password = password
        self.session = requests.Session()
        self.session.headers.update({"Accept": "application/json"})

    # ------------------------------------------------------------------
    # Autenticación
    # ------------------------------------------------------------------

    def login(self, timeout: Optional[Timeout] = None) -> None:
        """
        Abre una sesión nueva.

        Raises:
            ServiceNotConfigured: faltan la URL, el email o la contraseña.
            AuthRejected: DSpace rechazó las credenciales.
            ProtocolMismatch: la URL no es la de la API de DSpace, o el login no trae el token.
            ServiceError: cualquier otra falla del servicio.
        """
        self._check_configured()
        self.session.headers.pop("Authorization", None)
        self.session.cookies.clear()
        csrf = self._fetch_csrf(timeout)

        response = self._call(
            "POST", "/api/authn/login", timeout,
            data={"user": self.email, "password": self.password},
            headers={"Content-Type": "application/x-www-form-urlencoded", _CSRF_HEADER: csrf},
        )
        if response.status_code == 401:
            raise AuthRejected(
                SERVICE, "DSpace rechazó el login (401): revisar el email y la contraseña.",
                http_status=401, detail=response.text,
            )
        self._raise_for_fixed_route(response, "Error al iniciar sesión en DSpace")
        authorization = response.headers.get("Authorization", "")
        if not authorization.startswith("Bearer "):
            raise ProtocolMismatch(
                SERVICE, f"El login de DSpace en '{self.base_url}' no devolvió el token de sesión.",
                http_status=response.status_code,
            )
        self.session.headers["Authorization"] = authorization

    def _check_configured(self) -> None:
        if not (self.base_url and self.email and self.password):
            raise ServiceNotConfigured(
                SERVICE, "Falta configurar DSpace: DSPACE_BASE_URL, DSPACE_EMAIL y DSPACE_PASSWORD son obligatorias.",
            )

    def _fetch_csrf(self, timeout: Optional[Timeout]) -> str:
        """Pide un token CSRF nuevo; la cookie queda en la sesión."""
        response = self._call("GET", "/api/authn/status", timeout)
        self._raise_for_fixed_route(response, "Error al pedir el token CSRF a DSpace")
        token = (
            response.headers.get("DSPACE-XSRF-TOKEN")
            or response.headers.get(_CSRF_HEADER)
            or self.session.cookies.get(_CSRF_COOKIE)
        )
        if not token:
            raise ProtocolMismatch(
                SERVICE, f"'{self.base_url}' respondió sin el token CSRF: revisar que sea la URL de la API de DSpace.",
                http_status=response.status_code,
            )
        return token

    def _csrf(self, timeout: Optional[Timeout]) -> str:
        return self.session.cookies.get(_CSRF_COOKIE) or self._fetch_csrf(timeout)

    def _raise_for_fixed_route(self, response: requests.Response, message: str) -> None:
        """Las rutas del login existen siempre: un 404 indica que la URL configurada no es la de la API."""
        if response.status_code >= 400:
            raise error_for_response(SERVICE, response, f"{message} ('{self.base_url}')")

    # ------------------------------------------------------------------
    # Pedidos
    # ------------------------------------------------------------------

    def _call(self, method: str, path: str, timeout: Optional[Timeout], **kwargs: Any) -> requests.Response:
        """Un pedido, sin mirar el status. Solo traduce los errores de red."""
        url = f"{self.base_url}/{path.lstrip('/')}"
        with network_errors(SERVICE, _LABEL):
            return self.session.request(method, url, timeout=timeout or DEFAULT_TIMEOUT, **kwargs)

    def _request(
        self,
        method: str,
        path: str,
        *,
        timeout: Optional[Timeout] = None,
        headers: Optional[dict[str, Any]] = None,
        csrf: bool = True,
        **kwargs: Any,
    ) -> requests.Response:
        """Pedido autenticado. Renueva la sesión una vez ante un 401 y traduce las respuestas de error."""
        self._check_configured()

        def send() -> requests.Response:
            sent_headers = dict(headers or {})
            if csrf:
                sent_headers[_CSRF_HEADER] = self._csrf(timeout)
            return self._call(method, path, timeout, headers=sent_headers, **kwargs)

        response = send()
        if response.status_code == 401:
            logger.info("La sesión de DSpace venció o no existe: se inicia una nueva.")
            self.login(timeout)
            response = send()
        if response.status_code >= 400:
            raise error_for_response(
                SERVICE, response, f"Error de DSpace en {method} {path}", missing_resource=True,
            )
        return response

    def get(
        self, path: str, params: Optional[dict] = None, stream: bool = False, timeout: Optional[Timeout] = None,
    ) -> Any:
        """GET. Devuelve el JSON, `{}` si no hay contenido o, con `stream`, la respuesta sin leer."""
        response = self._request("GET", path, csrf=False, params=params, stream=stream, timeout=timeout)
        if stream:
            return response
        if response.status_code == 204 or not response.content:
            return {}
        return _parse_json(response)

    def get_content(self, path: str, timeout: Optional[Timeout] = None) -> bytes:
        """GET del contenido crudo (por ejemplo, un archivo de un proceso)."""
        return self._request("GET", path, csrf=False, timeout=timeout).content

    def post(
        self,
        path: str,
        json: Optional[dict] = None,
        data: Optional[dict] = None,
        files: Optional[dict] = None,
        extra_headers: Optional[dict] = None,
        timeout: Optional[Timeout] = None,
    ) -> Any:
        response = self._request(
            "POST", path, json=json, data=data, files=files, headers=extra_headers, timeout=timeout,
        )
        return _json_or(response, {"status_code": response.status_code})

    def put(
        self, path: str, json: Optional[dict] = None, extra_headers: Optional[dict] = None,
        timeout: Optional[Timeout] = None,
    ) -> Any:
        headers = {"Content-Type": "application/json", **(extra_headers or {})}
        response = self._request("PUT", path, json=json, headers=headers, timeout=timeout)
        return _json_or(response, {"status_code": response.status_code})

    def patch(
        self, path: str, json: Optional[list] = None, extra_headers: Optional[dict] = None,
        timeout: Optional[Timeout] = None,
    ) -> Any:
        """PATCH con JSON-Patch."""
        headers = {"Content-Type": "application/json", **(extra_headers or {})}
        response = self._request("PATCH", path, json=json, headers=headers, timeout=timeout)
        return _json_or(response, {"status_code": response.status_code})

    def delete(self, path: str, params: Optional[dict] = None, timeout: Optional[Timeout] = None) -> None:
        self._request("DELETE", path, params=params, timeout=timeout)

    def post_uri_list(self, path: str, uri: str, timeout: Optional[Timeout] = None) -> Any:
        """
        POST con cuerpo `text/uri-list`. DSpace lo usa para enviar un ítem al workflow y para tomar
        una tarea. Devuelve el JSON, o `{}` si no hay contenido.
        """
        response = self._request(
            "POST", path, data=uri, headers={"Content-Type": "text/uri-list"}, timeout=timeout,
        )
        return _json_or(response, {})

    # ------------------------------------------------------------------
    # Colecciones y procesos
    # ------------------------------------------------------------------

    def get_collection(self, uuid: str) -> dict[str, Any]:
        """
        Devuelve la colección `uuid`.

        Raises:
            ResourceNotFound: la colección no existe.
        """
        try:
            return self.get(f"/api/core/collections/{uuid}")
        except ResourceNotFound as exc:
            raise ResourceNotFound(
                SERVICE, f"La colección '{uuid}' no existe en DSpace.", http_status=exc.http_status, detail=exc.detail,
            ) from exc

    def launch_script(
        self, name: str, parameters: list[dict[str, str]], upload: Optional[tuple[str, bytes]] = None,
    ) -> dict[str, Any]:
        """
        Lanza un script de DSpace (`import`, `metadata-export`…) y devuelve el proceso creado.

        Si DSpace aceptó el pedido pero la respuesta no se puede interpretar, devuelve un diccionario
        sin `processId` en lugar de lanzar: el proceso puede estar corriendo.

        Args:
            parameters: parámetros del script, `{"name": "-a", "value": ""}`.
            upload:     nombre y contenido del archivo que recibe el script.
        """
        files: dict[str, Any] = {"properties": (None, jsonlib.dumps(parameters), "application/json")}
        if upload is not None:
            files["file"] = (*upload, "application/zip")
        response = self._request(
            # Sin Content-Type propio: `requests` arma el del multipart, con su separador
            "POST", f"/api/system/scripts/{name}/processes", files=files, headers={"Content-Type": None},
        )
        try:
            body = response.json()
        except ValueError:
            body = None
        return body if isinstance(body, dict) else {"unreadable_response": response.text}

    def get_process(self, process_id: str, timeout: Optional[Timeout] = None) -> dict[str, Any]:
        """Estado de un proceso (`processStatus`)."""
        return self.get(f"/api/system/processes/{process_id}", timeout=timeout)

    def process_files(self, process_id: str, timeout: Optional[Timeout] = None) -> list[dict[str, Any]]:
        """Archivos que generó un proceso."""
        data = self.get(f"/api/system/processes/{process_id}/files", timeout=timeout)
        return data.get("_embedded", {}).get("files", [])

    def download_process_file(
        self, files: list[dict[str, Any]], file_type: str, timeout: Optional[Timeout] = None,
    ) -> Optional[str]:
        """Texto del archivo de tipo `file_type` ("mapfile", "log"), o None si no está en `files`."""
        for file in files:
            if file.get("type") == file_type or file_type in file.get("name", ""):
                href = file.get("_links", {}).get("content", {}).get("href", "")
                if href:
                    # El enlace trae el host público de DSpace, que puede no ser el que usa el cliente
                    content = self.get_content(href.split("/server/")[-1], timeout=timeout)
                    return content.decode("utf-8", errors="replace")
        return None


def _parse_json(response: requests.Response) -> Any:
    try:
        return response.json()
    except ValueError as exc:
        raise ProtocolMismatch(
            SERVICE, "DSpace devolvió una respuesta que no es JSON.",
            http_status=response.status_code, detail=response.text,
        ) from exc


def _json_or(response: requests.Response, default: dict[str, Any]) -> Any:
    """JSON de una escritura, o `default` si DSpace no devolvió contenido (201 y 204 sin cuerpo)."""
    if response.content and response.headers.get("Content-Type", "").startswith("application/json"):
        return _parse_json(response)
    return default
