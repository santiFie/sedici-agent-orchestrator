"""Routers HTML. `router` agrupa todas las vistas y lo monta `apps.api.main`."""

from fastapi import APIRouter

from apps.web.views import account, admin, approvals, auth, home, imports, runs

router = APIRouter(include_in_schema=False)
router.include_router(auth.router)
router.include_router(account.router)
router.include_router(home.router)
router.include_router(runs.router)
router.include_router(imports.router)
router.include_router(approvals.router)
router.include_router(admin.router)
