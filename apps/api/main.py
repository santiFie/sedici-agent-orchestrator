"""
Aplicación FastAPI: API JSON (`/api/*`), páginas Jinja (`apps/web`) y estáticos.

    uvicorn apps.api.main:app --host 0.0.0.0 --port 8010

Orden de una request:
    OriginCheckMiddleware (CSRF) → router → dependencias (sesión de base,
    CurrentUser, permiso) → endpoint/vista → handlers de error.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from urllib.parse import quote

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from apps.api.deps import wants_html
from apps.api.middleware import OriginCheckMiddleware
from apps.api.routes import admin, approvals, auth, health, imports, runs
from apps.web.rendering import STATIC_DIR, render
from apps.web.views import router as web_router
from packages.platform.config import get_settings
from packages.platform.db.session import dispose_engine
from packages.platform.queue import queue_app

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    # La api solo encola jobs: abre el pool de Procrastinate pero no ejecuta tareas.
    async with queue_app.open_async():
        yield
    await dispose_engine()


def _html_error(request: Request, status_code: int, message: str | None) -> Response:
    if status_code == 401:
        target = f"/login?next={quote(request.url.path)}"
        if request.headers.get("hx-request"):
            return Response(status_code=204, headers={"HX-Redirect": target})
        return RedirectResponse(target, status_code=303)
    template = {403: "errors/403.html", 404: "errors/404.html"}.get(status_code, "errors/error.html")
    return render(request, template, {"message": message}, status_code=status_code)


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title="Plataforma de importación SEDICI",
        version="0.1.0",
        lifespan=lifespan,
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
        redoc_url=None,
    )
    app.add_middleware(OriginCheckMiddleware, allowed_origin=settings.allowed_origin)

    api_prefix = "/api"
    app.include_router(health.router, prefix=api_prefix)
    app.include_router(auth.router, prefix=api_prefix)
    app.include_router(runs.router, prefix=api_prefix)
    app.include_router(imports.router, prefix=api_prefix)
    app.include_router(approvals.router, prefix=api_prefix)
    app.include_router(admin.router, prefix=api_prefix)
    app.include_router(web_router)
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException) -> Response:
        if wants_html(request):
            return _html_error(request, exc.status_code, exc.detail if exc.status_code != 404 else None)
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> Response:
        if wants_html(request):
            return _html_error(request, 422, "Los datos enviados no son válidos.")
        return JSONResponse({"detail": exc.errors()}, status_code=422)

    @app.exception_handler(Exception)
    async def unexpected_error(request: Request, exc: Exception) -> Response:
        logger.exception("Error no controlado en %s %s", request.method, request.url.path)
        if wants_html(request):
            return _html_error(request, 500, None)
        return JSONResponse({"detail": "Error interno"}, status_code=500)

    return app


app = create_app()
